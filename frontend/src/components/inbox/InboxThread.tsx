"use client";

/**
 * One WhatsApp conversation: what was said, and the box to answer in.
 *
 * Mounted with `key={chat.id}`, so everything here belongs to one chat and a
 * different chat is a different component. It keeps itself current from the
 * shell's socket (`subscribeRealtime`) rather than being handed messages, and
 * after a dropped connection it re-reads the newest page, because a socket
 * that was down cannot say what it missed.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  Ban,
  Check,
  CheckCheck,
  CircleAlert,
  Clock3,
  Download,
  FileText,
  Loader2,
  MapPin,
  RotateCcw,
  Send,
} from "lucide-react";

import { ApiError } from "@/lib/api";
import { formatDateFull, formatDayLong } from "@/lib/format";
import {
  inboxMediaUrl,
  listInboxMessages,
  replyBlockText,
  retryInboxMessage,
  sendInboxMessage,
  type InboxChat,
  type InboxMessage,
} from "@/lib/inbox";
import { subscribeRealtime } from "@/lib/realtime";
import styles from "@/screens/Inbox.module.css";

const PAGE_SIZE = 50;
/** Closer to the end than this, and a new message scrolls into view by itself. */
const NEAR_BOTTOM_PX = 140;
const MAX_TEXT = 4096;
const WARN_WINDOW_MS = 4 * 60 * 60 * 1000;

type Toast = (message: string, type?: "success" | "error" | "info") => void;

interface InboxThreadProps {
  chat: InboxChat;
  onToast: Toast;
  /** Ask the screen to re-read this chat: the server refused a send for a reason the chat should now show. */
  onChatStale: () => void;
}

function clockOf(value: string | null): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const hours = date.getHours();
  return `${hours % 12 || 12}:${String(date.getMinutes()).padStart(2, "0")} ${hours < 12 ? "am" : "pm"}`;
}

function dayKeyOf(value: string | null): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;
}

function dayLabelOf(value: string | null, now: number): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const today = new Date(now);
  const startOf = (day: Date) => new Date(day.getFullYear(), day.getMonth(), day.getDate()).getTime();
  const days = Math.round((startOf(today) - startOf(date)) / 86_400_000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  return date.getFullYear() === today.getFullYear() ? formatDayLong(date) : formatDateFull(date);
}

function sizeOf(bytes: number | null): string {
  if (!bytes || bytes <= 0) return "";
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function remainingText(ms: number): string {
  const minutes = Math.max(1, Math.round(ms / 60_000));
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours}h ${rest}m` : `${hours}h`;
}

/**
 * Put a message where it belongs: over its earlier self when it is an update,
 * otherwise after the last message that is not newer. Messages arriving in the
 * same second keep the order they arrived in.
 */
function place(list: InboxMessage[], message: InboxMessage): InboxMessage[] {
  const index = list.findIndex((row) => row.id === message.id);
  if (index >= 0) {
    const next = list.slice();
    next[index] = message;
    return next;
  }
  const at = message.at ?? "";
  let position = list.length;
  while (position > 0 && (list[position - 1].at ?? "") > at) position -= 1;
  return [...list.slice(0, position), message, ...list.slice(position)];
}

/** Who wrote an outgoing message, and where: the inbox, the phone itself, or the bot on the same number. */
function writerOf(message: InboxMessage): string {
  if (message.direction !== "out") return "";
  if (message.origin === "bot") return "WhatsApp bot";
  if (message.origin === "inbox") return message.sender_name || "Sent from the CRM";
  const who = message.sender_name ? `${message.sender_name} · ` : "";
  return `${who}from the phone`;
}

const LINK = /(https?:\/\/[^\s<>"']+)/g;

function Words({ text }: { text: string }) {
  const parts = text.split(LINK);
  return (
    <>
      {parts.map((part, index) =>
        index % 2 === 1 ? (
          <a key={index} href={part} target="_blank" rel="noopener noreferrer nofollow">{part}</a>
        ) : (
          <span key={index}>{part}</span>
        ),
      )}
    </>
  );
}

function Ticks({ message }: { message: InboxMessage }) {
  if (message.direction !== "out") return null;
  switch (message.status) {
    case "sending":
      return <Clock3 size={13} aria-label="Sending" />;
    case "sent":
      return <Check size={14} aria-label="Sent" />;
    case "delivered":
      return <CheckCheck size={14} aria-label="Delivered" />;
    case "read":
    case "played":
      return <CheckCheck size={14} className={styles.tickRead} aria-label="Read" />;
    case "failed":
      return <CircleAlert size={13} className={styles.tickFailed} aria-label="Not sent" />;
    default:
      return null;
  }
}

function Attachment({ message, onSettled }: { message: InboxMessage; onSettled: () => void }) {
  const media = message.media;
  if (!media) return null;

  if (media.state === "pending") {
    return (
      <p className={styles.mediaNote}>
        <Loader2 size={14} className="icon-spin" aria-hidden="true" /> Fetching the file from WhatsApp…
      </p>
    );
  }
  if (media.state === "too_large") {
    return <p className={styles.mediaNote}>This file is too large to keep in the CRM. It is still in WhatsApp on the phone.</p>;
  }
  if (media.state !== "stored") {
    const fromBefore = message.type === "media_placeholder" || message.origin === "history";
    return (
      <p className={styles.mediaNote}>
        {fromBefore
          ? "A photo or file sent before this number was connected. It is still in WhatsApp on the phone."
          : "This file is no longer available from WhatsApp."}
      </p>
    );
  }

  const url = inboxMediaUrl(message.id);
  if (message.type === "image" || message.type === "sticker") {
    return (
      <a className={styles.photo} href={url} target="_blank" rel="noopener noreferrer" aria-label="Open the photo in a new tab">
        {/* eslint-disable-next-line @next/next/no-img-element -- served by the API behind the session, not a static asset */}
        <img src={url} alt={message.text || "Photo"} loading="lazy" onLoad={onSettled} />
      </a>
    );
  }
  if (message.type === "audio") {
    return <audio className={styles.audio} controls preload="none" src={url} aria-label={media.voice ? "Voice message" : "Audio"} />;
  }
  if (message.type === "video") {
    return <video className={styles.video} controls preload="metadata" src={url} onLoadedMetadata={onSettled} />;
  }
  return (
    <a className={styles.file} href={url} target="_blank" rel="noopener noreferrer">
      <FileText size={18} aria-hidden="true" />
      <span className={styles.fileName}>{media.filename || "Document"}</span>
      {sizeOf(media.size) && <span className={styles.fileSize}>{sizeOf(media.size)}</span>}
      <Download size={15} aria-hidden="true" />
    </a>
  );
}

function Bubble({
  message,
  retrying,
  onRetry,
  onSettled,
}: {
  message: InboxMessage;
  retrying: boolean;
  onRetry: (message: InboxMessage) => void;
  onSettled: () => void;
}) {
  const out = message.direction === "out";
  const failed = out && message.status === "failed";
  const writer = writerOf(message);
  const caption = message.media ? message.text : "";
  const choices = message.revoked ? [] : (message.choices ?? []);

  let body: React.ReactNode;
  if (message.revoked) {
    body = (
      <p className={styles.quietLine}>
        <Ban size={13} aria-hidden="true" /> This message was deleted
      </p>
    );
  } else if (message.media) {
    body = (
      <>
        <Attachment message={message} onSettled={onSettled} />
        {caption && <p className={styles.text}><Words text={caption} /></p>}
      </>
    );
  } else if (message.type === "location" && message.location) {
    const { latitude, longitude } = message.location;
    body = (
      <a
        className={styles.file}
        href={`https://www.google.com/maps?q=${encodeURIComponent(`${latitude},${longitude}`)}`}
        target="_blank"
        rel="noopener noreferrer"
      >
        <MapPin size={18} aria-hidden="true" />
        <span className={styles.fileName}>{message.text || "Location"}</span>
      </a>
    );
  } else if (!message.text && choices.length > 0 && message.type !== "unsupported") {
    // Buttons sent without words above them: the buttons are the message.
    body = null;
  } else if (message.type === "unsupported" || !message.text) {
    body = (
      <p className={styles.quietLine}>
        {message.type === "unsupported" || message.type === "text"
          ? "This kind of message can't be shown here. It is in WhatsApp on the phone."
          : `${message.type.replaceAll("_", " ")} message. Open WhatsApp on the phone to see it.`}
      </p>
    );
  } else {
    body = <p className={styles.text}><Words text={message.text} /></p>;
  }

  return (
    <li className={`${styles.row} ${out ? styles.rowOut : styles.rowIn}`}>
      <div className={`${styles.bubble} ${out ? styles.bubbleOut : styles.bubbleIn} ${failed ? styles.bubbleFailed : ""}`}>
        {writer && <span className={styles.writer}>{writer}</span>}
        {body}
        {choices.length > 0 && (
          // A record of what the person was offered, so nothing here is pressable.
          <ul className={styles.choices} aria-label="Choices offered">
            {choices.map((choice, index) => (
              <li key={index}>{choice}</li>
            ))}
          </ul>
        )}
        <span className={styles.meta}>
          {message.edited && !message.revoked && <span>edited</span>}
          <time dateTime={message.at ?? undefined}>{clockOf(message.at)}</time>
          <Ticks message={message} />
        </span>
        {message.reaction && <span className={styles.reaction} aria-label={`Reaction ${message.reaction}`}>{message.reaction}</span>}
      </div>
      {failed && (
        <div className={styles.failure} role="status">
          <span>Not sent{message.error?.message ? `: ${message.error.message}` : "."}</span>
          {/* Only what was written here can be sent again from here: the bot's and the phone's are theirs to repeat. */}
          {message.origin === "inbox" && (
            <button type="button" className={styles.retry} disabled={retrying} onClick={() => onRetry(message)}>
              {retrying ? <Loader2 size={13} className="icon-spin" aria-hidden="true" /> : <RotateCcw size={13} aria-hidden="true" />}
              Try again
            </button>
          )}
        </div>
      )}
    </li>
  );
}

export default function InboxThread({ chat, onToast, onChatStale }: InboxThreadProps) {
  const chatId = chat.id;
  const [messages, setMessages] = useState<InboxMessage[]>([]);
  const [hasOlder, setHasOlder] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [error, setError] = useState("");
  /** Bumped to re-read the newest page: the first load, a retry, and after a reconnect. */
  const [readKey, setReadKey] = useState(0);

  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [retryingId, setRetryingId] = useState<string | null>(null);
  /** Somebody else answered first: their words, and the message to have read before sending. */
  const [conflict, setConflict] = useState<{ message: string; seen: string | null } | null>(null);
  const [newBelow, setNewBelow] = useState(false);
  const [now, setNow] = useState(() => Date.now());

  const listRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  /** Whether the reader is at the end, and so should be kept there. */
  const stickRef = useRef(true);
  /** Set before older messages are added above, so the view does not jump. */
  const anchorRef = useRef<{ height: number; top: number } | null>(null);

  // ---- reading ----------------------------------------------------------- //
  useEffect(() => {
    let cancelled = false;
    listInboxMessages(chatId, { limit: PAGE_SIZE })
      .then((page) => {
        if (cancelled) return;
        setMessages((current) => {
          if (!current.length) return page.items;
          // A re-read after a reconnect. When the newest page does not reach
          // back to what is on screen, there is a gap nobody loaded: start
          // again from the page rather than draw a conversation with a hole.
          const newestHeld = current[current.length - 1]?.at ?? "";
          const oldestRead = page.items[0]?.at ?? "";
          if (page.has_more && oldestRead > newestHeld) return page.items;
          return page.items.reduce(place, current);
        });
        setHasOlder((current) => current || page.has_more);
        setError("");
      })
      .catch((reason: unknown) => {
        if (cancelled) return;
        setError(reason instanceof Error ? reason.message : "Could not load this conversation.");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [chatId, readKey]);

  useEffect(
    () =>
      subscribeRealtime((event) => {
        if (event.type === "connected") {
          setReadKey((key) => key + 1);
          return;
        }
        if (event.type === "inbox_message" && event.chat_id === chatId) {
          setMessages((list) => place(list, event.message));
          if (event.live && !stickRef.current) setNewBelow(true);
          return;
        }
        if (event.type === "inbox_status" && event.chat_id === chatId) {
          setMessages((list) =>
            list.map((row) => (row.id === event.message_id ? { ...row, status: event.status, error: event.error } : row)),
          );
        }
      }),
    [chatId],
  );

  // The day separators and the reply-window countdown both read the clock.
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  const loadOlder = useCallback(() => {
    const oldest = messages[0];
    const box = listRef.current;
    if (!oldest || loadingOlder) return;
    setLoadingOlder(true);
    listInboxMessages(chatId, { before: oldest.id, limit: PAGE_SIZE })
      .then((page) => {
        if (box) anchorRef.current = { height: box.scrollHeight, top: box.scrollTop };
        setMessages((current) => {
          const held = new Set(current.map((row) => row.id));
          return [...page.items.filter((row) => !held.has(row.id)), ...current];
        });
        setHasOlder(page.has_more);
      })
      .catch((reason: unknown) => {
        onToast(reason instanceof Error ? reason.message : "Could not load earlier messages.", "error");
      })
      .finally(() => setLoadingOlder(false));
  }, [chatId, loadingOlder, messages, onToast]);

  // ---- staying at the end ------------------------------------------------ //
  const toEnd = useCallback(() => {
    const box = listRef.current;
    if (!box) return;
    box.scrollTop = box.scrollHeight;
    stickRef.current = true;
    setNewBelow(false);
  }, []);

  useLayoutEffect(() => {
    const box = listRef.current;
    if (!box) return;
    const anchor = anchorRef.current;
    if (anchor) {
      anchorRef.current = null;
      box.scrollTop = box.scrollHeight - anchor.height + anchor.top;
      return;
    }
    if (stickRef.current) box.scrollTop = box.scrollHeight;
  }, [messages, loading]);

  const onScroll = useCallback(() => {
    const box = listRef.current;
    if (!box) return;
    const near = box.scrollHeight - box.scrollTop - box.clientHeight < NEAR_BOTTOM_PX;
    stickRef.current = near;
    if (near) setNewBelow(false);
  }, []);

  /** A photo finished loading and grew the list: keep the end in view. */
  const onSettled = useCallback(() => {
    const box = listRef.current;
    if (box && stickRef.current) box.scrollTop = box.scrollHeight;
  }, []);

  // ---- replying ---------------------------------------------------------- //
  const lastId = messages.length ? messages[messages.length - 1].id : null;

  const send = useCallback(
    (seen: string | null) => {
      const text = draft.trim();
      if (!text || sending) return;
      setSending(true);
      setConflict(null);
      sendInboxMessage(chatId, text, seen)
        .then((message) => {
          stickRef.current = true;
          setMessages((list) => place(list, message));
          setDraft("");
          if (inputRef.current) inputRef.current.style.height = "";
          if (message.status === "failed") {
            onToast("WhatsApp did not accept that message. It is kept in the chat so you can try again.", "error");
          }
        })
        .catch((reason: unknown) => {
          if (reason instanceof ApiError && reason.code === "someone_replied") {
            const seenNow = typeof reason.data?.message_id === "string" ? reason.data.message_id : null;
            setConflict({ message: reason.message, seen: seenNow });
            setReadKey((key) => key + 1);
            return;
          }
          onToast(reason instanceof Error ? reason.message : "Could not send the message.", "error");
          // The reply window or the number's connection changed under us.
          if (reason instanceof ApiError && reason.status === 409) onChatStale();
        })
        .finally(() => {
          setSending(false);
          inputRef.current?.focus();
        });
    },
    [chatId, draft, onChatStale, onToast, sending],
  );

  const retry = useCallback(
    (message: InboxMessage) => {
      setRetryingId(message.id);
      retryInboxMessage(message.id)
        .then((fresh) => {
          setMessages((list) => place(list, fresh));
          if (fresh.status === "failed") onToast("WhatsApp refused it again.", "error");
        })
        .catch((reason: unknown) => {
          onToast(reason instanceof Error ? reason.message : "Could not send the message.", "error");
          if (reason instanceof ApiError && reason.status === 409) onChatStale();
        })
        .finally(() => setRetryingId(null));
    },
    [onChatStale, onToast],
  );

  const expiresAt = chat.window_expires_at ? new Date(chat.window_expires_at).getTime() : null;
  const remaining = chat.can_reply && expiresAt ? expiresAt - now : null;
  // The 24 hours can run out while the chat is sitting open.
  const lapsed = remaining !== null && remaining <= 0;
  const blocked = !chat.can_reply || lapsed;
  const blockText = lapsed ? replyBlockText({ reason: "window_closed" }) : replyBlockText(chat);

  const rows = useMemo(() => {
    const out: Array<{ kind: "day"; key: string; label: string } | { kind: "message"; key: string; message: InboxMessage }> = [];
    let previous = "";
    for (const message of messages) {
      const day = dayKeyOf(message.at);
      if (day && day !== previous) {
        out.push({ kind: "day", key: `day-${day}`, label: dayLabelOf(message.at, now) });
        previous = day;
      }
      out.push({ kind: "message", key: message.id, message });
    }
    return out;
  }, [messages, now]);

  return (
    <div className={styles.thread}>
      <div className={styles.messages} ref={listRef} onScroll={onScroll} tabIndex={0} aria-label={`Conversation with ${chat.name}`}>
        {loading ? (
          <p className={styles.threadNote}><Loader2 size={16} className="icon-spin" aria-hidden="true" /> Loading the conversation…</p>
        ) : error && !messages.length ? (
          <div className={styles.threadNote}>
            <span>{error}</span>
            <button type="button" className="ds-ghost-btn is-sm" onClick={() => { setLoading(true); setReadKey((key) => key + 1); }}>Try again</button>
          </div>
        ) : (
          <>
            {hasOlder && (
              <button type="button" className={styles.older} disabled={loadingOlder} onClick={loadOlder}>
                {loadingOlder && <Loader2 size={13} className="icon-spin" aria-hidden="true" />}
                {loadingOlder ? "Loading…" : "Show earlier messages"}
              </button>
            )}
            {!messages.length && <p className={styles.threadNote}>No messages in this chat yet.</p>}
            <ol className={styles.rows}>
              {rows.map((row) =>
                row.kind === "day" ? (
                  <li key={row.key} className={styles.day}><span>{row.label}</span></li>
                ) : (
                  <Bubble
                    key={row.key}
                    message={row.message}
                    retrying={retryingId === row.message.id}
                    onRetry={retry}
                    onSettled={onSettled}
                  />
                ),
              )}
            </ol>
          </>
        )}
      </div>

      {newBelow && (
        <button type="button" className={styles.jump} onClick={toEnd}>
          <ArrowDown size={14} aria-hidden="true" /> New message
        </button>
      )}

      {blocked ? (
        <p className={styles.blocked} role="note">{blockText}</p>
      ) : (
        <form
          className={styles.composer}
          onSubmit={(event) => {
            event.preventDefault();
            send(lastId);
          }}
        >
          {conflict && (
            <div className={styles.conflict} role="alert">
              <span>{conflict.message}</span>
              <span className={styles.conflictActions}>
                <button type="button" className="ds-ghost-btn is-sm" onClick={() => setConflict(null)}>Keep editing</button>
                <button type="button" className="ds-primary-btn" disabled={sending} onClick={() => send(conflict.seen)}>Send mine too</button>
              </span>
            </div>
          )}
          {remaining !== null && remaining < WARN_WINDOW_MS && (
            <p className={styles.windowNote}>
              WhatsApp closes the reply window in {remainingText(remaining)}. After that, replies go from the phone.
            </p>
          )}
          <div className={styles.composerRow}>
            <textarea
              ref={inputRef}
              className={styles.input}
              rows={1}
              value={draft}
              maxLength={MAX_TEXT}
              placeholder={`Reply to ${chat.name}`}
              aria-label={`Reply to ${chat.name}`}
              onChange={(event) => {
                setDraft(event.target.value);
                const box = event.target;
                box.style.height = "auto";
                box.style.height = `${Math.min(box.scrollHeight, 168)}px`;
              }}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  send(lastId);
                }
              }}
            />
            <button type="submit" className={styles.send} disabled={!draft.trim() || sending} aria-label="Send">
              {sending ? <Loader2 size={17} className="icon-spin" aria-hidden="true" /> : <Send size={17} aria-hidden="true" />}
            </button>
          </div>
        </form>
      )}
    </div>
  );
}
