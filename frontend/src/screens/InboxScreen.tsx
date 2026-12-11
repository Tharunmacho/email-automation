"use client";

/**
 * The shared WhatsApp inbox.
 *
 * Three panes: the chats of every WhatsApp number this account may read, the
 * conversation that is open, and what is known about the person in it. The
 * numbers are staff members' own phones on the WhatsApp Business app (and any
 * API-only line): the owner keeps using the app on their phone, and everything
 * said there shows up here too, marked as sent "from the phone".
 *
 * Which numbers an account sees is the server's decision. An administrator
 * sees them all and manages them from "Numbers"; everyone else sees the ones
 * they own or were given.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUpRight,
  ChevronLeft,
  Loader2,
  MessagesSquare,
  PanelRight,
  Search,
  Settings2,
  Smartphone,
  TriangleAlert,
} from "lucide-react";

import InboxDetails from "@/components/inbox/InboxDetails";
import InboxNumbersDialog from "@/components/inbox/InboxNumbersDialog";
import InboxThread from "@/components/inbox/InboxThread";
import Select from "@/components/ui/Select";
import { formatDateFull, formatDayShort, initialsOf } from "@/lib/format";
import {
  disconnectReasonText,
  formatWhatsAppNumber,
  isNotLinked,
  getInboxChat,
  getInboxConfig,
  linkInboxCandidate,
  listInboxChats,
  listInboxNumbers,
  markInboxChatRead,
  updateInboxChat,
  type InboxChat,
  type InboxConfig,
  type InboxNumber,
  type InboxView,
} from "@/lib/inbox";
import { subscribeRealtime } from "@/lib/realtime";
import type { AuthUser, CandidateRecord } from "@/types";

import styles from "./Inbox.module.css";

type Toast = (message: string, type?: "success" | "error" | "info") => void;

interface InboxScreenProps {
  user: AuthUser;
  /** The candidates this account can read, for linking a chat to one. */
  candidates: CandidateRecord[];
  onOpenCandidate?: (candidateId: string) => void;
  onToast: Toast;
}

const ALL_NUMBERS = "__all__";
const PAGE_SIZE = 40;

const VIEWS: { id: InboxView; label: string }[] = [
  { id: "all", label: "All" },
  { id: "mine", label: "Mine" },
  { id: "unassigned", label: "Unassigned" },
  { id: "unread", label: "Unread" },
  { id: "closed", label: "Closed" },
];

const EMPTY_VIEW: Record<InboxView, string> = {
  all: "No chats yet. They appear here as soon as someone writes to a connected number.",
  mine: "No open chat is assigned to you.",
  unassigned: "Every open chat has someone handling it.",
  unread: "Nothing unread.",
  closed: "No closed chats.",
};

interface Filters {
  number: string;
  view: InboxView;
  search: string;
  selectedId: string | null;
  userId: string;
}

function fits(chat: InboxChat, filters: Filters): boolean {
  if (filters.number !== ALL_NUMBERS && chat.number_id !== filters.number) return false;
  if (filters.view === "closed") return chat.status === "closed";
  if (chat.status === "closed") return false;
  if (filters.view === "mine") return chat.assigned_to === filters.userId;
  if (filters.view === "unassigned") return !chat.assigned_to;
  if (filters.view === "unread") return chat.unread_count > 0;
  return true;
}

function byRecent(a: InboxChat, b: InboxChat): number {
  return (b.last_message_at ?? "").localeCompare(a.last_message_at ?? "");
}

function whenOf(value: string | null, now: number): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const today = new Date(now);
  const startOf = (day: Date) => new Date(day.getFullYear(), day.getMonth(), day.getDate()).getTime();
  const days = Math.round((startOf(today) - startOf(date)) / 86_400_000);
  if (days <= 0) {
    const hours = date.getHours();
    return `${hours % 12 || 12}:${String(date.getMinutes()).padStart(2, "0")} ${hours < 12 ? "am" : "pm"}`;
  }
  if (days === 1) return "Yesterday";
  return date.getFullYear() === today.getFullYear() ? formatDayShort(date) : formatDateFull(date);
}

export default function InboxScreen({ user, candidates, onOpenCandidate, onToast }: InboxScreenProps) {
  const [config, setConfig] = useState<InboxConfig | null>(null);
  const [numbers, setNumbers] = useState<InboxNumber[]>([]);
  const [numbersLoaded, setNumbersLoaded] = useState(false);
  const [numbersKey, setNumbersKey] = useState(0);

  const [numberFilter, setNumberFilter] = useState(ALL_NUMBERS);
  const [view, setView] = useState<InboxView>("all");
  const [query, setQuery] = useState("");
  /** `query`, once the typing has paused. */
  const [search, setSearch] = useState("");

  const [chats, setChats] = useState<InboxChat[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [chatsLoading, setChatsLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [chatsError, setChatsError] = useState("");
  const [chatsKey, setChatsKey] = useState(0);

  const [selected, setSelected] = useState<InboxChat | null>(null);
  const [busy, setBusy] = useState(false);
  const [showDetails, setShowDetails] = useState(
    () => typeof window !== "undefined" && window.matchMedia("(min-width: 1320px)").matches,
  );
  const [showNumbers, setShowNumbers] = useState(false);
  const [now, setNow] = useState(() => Date.now());

  const selectedId = selected?.id ?? null;
  /** What the live handler compares against, without resubscribing on every keystroke. */
  const filters = useRef<Filters>({ number: ALL_NUMBERS, view: "all", search: "", selectedId: null, userId: user.id });
  useEffect(() => {
    filters.current = { number: numberFilter, view, search, selectedId, userId: user.id };
  }, [numberFilter, view, search, selectedId, user.id]);

  // ---- what this deployment can do, and the numbers ---------------------- //
  useEffect(() => {
    let cancelled = false;
    getInboxConfig()
      .then((response) => {
        if (cancelled) return;
        // The same answer keeps the same object, so nothing that hangs off it starts over.
        setConfig((current) => (current && JSON.stringify(current) === JSON.stringify(response) ? current : response));
      })
      .catch(() => {
        // The screen works without it; only the "Numbers" button depends on it.
      });
    return () => {
      cancelled = true;
    };
    // Read again when the numbers dialog opens or closes: whether messages can
    // reach the server is what that dialog reports, and it changes without a reload.
  }, [showNumbers]);

  useEffect(() => {
    let cancelled = false;
    listInboxNumbers()
      .then((response) => {
        if (!cancelled) setNumbers(response.items);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setChatsError(reason instanceof Error ? reason.message : "Could not load the WhatsApp numbers.");
      })
      .finally(() => {
        if (!cancelled) setNumbersLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, [numbersKey]);

  // ---- the chat list ----------------------------------------------------- //
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setSearch((current) => {
        const next = query.trim();
        if (next !== current) setChatsLoading(true);
        return next;
      });
    }, 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  useEffect(() => {
    let cancelled = false;
    listInboxChats({
      number: numberFilter === ALL_NUMBERS ? undefined : numberFilter,
      view,
      q: search,
      limit: PAGE_SIZE,
    })
      .then((page) => {
        if (cancelled) return;
        setChats(page.items);
        setHasMore(page.has_more);
        setChatsError("");
        // The open chat may have changed while this screen was not listening.
        setSelected((current) => page.items.find((row) => row.id === current?.id) ?? current);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setChatsError(reason instanceof Error ? reason.message : "Could not load the chats.");
      })
      .finally(() => {
        if (!cancelled) setChatsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [numberFilter, view, search, chatsKey]);

  const loadMore = useCallback(() => {
    const last = chats[chats.length - 1];
    if (!last?.last_message_at || loadingMore) return;
    setLoadingMore(true);
    listInboxChats({
      number: numberFilter === ALL_NUMBERS ? undefined : numberFilter,
      view,
      q: search,
      before: last.last_message_at,
      limit: PAGE_SIZE,
    })
      .then((page) => {
        setChats((current) => {
          const held = new Set(current.map((row) => row.id));
          return [...current, ...page.items.filter((row) => !held.has(row.id))];
        });
        setHasMore(page.has_more);
      })
      .catch((reason: unknown) => {
        onToast(reason instanceof Error ? reason.message : "Could not load more chats.", "error");
      })
      .finally(() => setLoadingMore(false));
  }, [chats, loadingMore, numberFilter, onToast, search, view]);

  /** Fold one chat's new state into the list and the open conversation. */
  const applyChat = useCallback((chat: InboxChat | null, chatId: string) => {
    const current = filters.current;
    if (!chat) {
      setChats((list) => list.filter((row) => row.id !== chatId));
      setSelected((open) => (open?.id === chatId ? null : open));
      return;
    }
    setSelected((open) => (open?.id === chat.id ? chat : open));
    setChats((list) => {
      const held = list.some((row) => row.id === chat.id);
      // The open chat stays listed even when it stops fitting the tab (reading
      // it in "Unread", say), so it does not vanish from under the reader.
      const wanted = fits(chat, current) || chat.id === current.selectedId;
      if (!wanted) return held ? list.filter((row) => row.id !== chat.id) : list;
      // Search results only change when the search does.
      if (!held && current.search) return list;
      const next = held ? list.map((row) => (row.id === chat.id ? chat : row)) : [chat, ...list];
      return next.sort(byRecent);
    });
  }, []);

  // ---- marking read ------------------------------------------------------ //
  const readTimer = useRef<number | null>(null);
  const markRead = useCallback(
    (chatId: string) => {
      if (readTimer.current) window.clearTimeout(readTimer.current);
      readTimer.current = window.setTimeout(() => {
        readTimer.current = null;
        if (document.visibilityState !== "visible") return;
        markInboxChatRead(chatId)
          .then((chat) => applyChat(chat, chat.id))
          .catch(() => {
            // Not worth a toast: the count corrects itself on the next event.
          });
      }, 500);
    },
    [applyChat],
  );
  useEffect(
    () => () => {
      if (readTimer.current) window.clearTimeout(readTimer.current);
    },
    [],
  );

  // A chat left open in a background tab is read when the tab is looked at again.
  const unreadOpen = selected && selected.unread_count > 0 ? selected.id : null;
  useEffect(() => {
    if (!unreadOpen) return;
    const onVisible = () => {
      if (document.visibilityState === "visible") markRead(unreadOpen);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [markRead, unreadOpen]);

  // ---- live updates ------------------------------------------------------ //
  const numbersTimer = useRef<number | null>(null);
  const refreshNumbersSoon = useCallback(() => {
    if (numbersTimer.current) return;
    numbersTimer.current = window.setTimeout(() => {
      numbersTimer.current = null;
      setNumbersKey((key) => key + 1);
    }, 1500);
  }, []);
  useEffect(
    () => () => {
      if (numbersTimer.current) window.clearTimeout(numbersTimer.current);
    },
    [],
  );

  useEffect(
    () =>
      subscribeRealtime((event) => {
        switch (event.type) {
          case "connected":
            // The socket was down and cannot say what it missed.
            setNumbersKey((key) => key + 1);
            setChatsKey((key) => key + 1);
            break;
          case "inbox_message":
            applyChat(event.chat, event.chat_id);
            if (event.live && event.message.direction === "in" && event.chat_id === filters.current.selectedId) {
              markRead(event.chat_id);
            }
            refreshNumbersSoon();
            break;
          case "inbox_chat":
            applyChat(event.chat, event.chat_id);
            refreshNumbersSoon();
            break;
          case "inbox_number":
            setNumbers((list) => list.map((row) => (row.id === event.number.id ? { ...row, ...event.number } : row)));
            // Whether a reply can be sent depends on the number: read the chats again.
            setNumbersKey((key) => key + 1);
            setChatsKey((key) => key + 1);
            break;
          case "inbox_history":
            setNumbers((list) => list.map((row) => (row.id === event.number.id ? { ...row, ...event.number } : row)));
            if (event.chats) setChatsKey((key) => key + 1);
            break;
          default:
            break;
        }
      }),
    [applyChat, markRead, refreshNumbersSoon],
  );

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);

  // ---- acting on the open chat ------------------------------------------- //
  const open = useCallback(
    (chat: InboxChat) => {
      setSelected(chat);
      if (chat.unread_count > 0) markRead(chat.id);
    },
    [markRead],
  );

  const change = useCallback(
    (work: Promise<InboxChat>, failed: string) => {
      setBusy(true);
      work
        .then((chat) => applyChat(chat, chat.id))
        .catch((reason: unknown) => onToast(reason instanceof Error ? reason.message : failed, "error"))
        .finally(() => setBusy(false));
    },
    [applyChat, onToast],
  );

  const refreshSelected = useCallback(() => {
    if (!selectedId) return;
    getInboxChat(selectedId)
      .then((chat) => applyChat(chat, chat.id))
      .catch(() => applyChat(null, selectedId));
  }, [applyChat, selectedId]);

  const chooseView = (next: InboxView) => {
    if (next === view) return;
    setChatsLoading(true);
    setView(next);
  };
  const chooseNumber = (next: string) => {
    if (next === numberFilter) return;
    setChatsLoading(true);
    setNumberFilter(next);
  };

  const live = useMemo(() => numbers.filter((number) => number.status !== "removed"), [numbers]);
  const numberOf = useCallback((id: string) => numbers.find((number) => number.id === id), [numbers]);
  const selectedNumber = selected ? numberOf(selected.number_id) : undefined;
  const canManage = Boolean(config?.can_manage);
  const showNumberOnRows = numberFilter === ALL_NUMBERS && live.length > 1;

  const numberOptions = useMemo(
    () => [
      { value: ALL_NUMBERS, label: "All numbers" },
      ...live.map((number) => ({
        value: number.id,
        label: number.label || formatWhatsAppNumber(number.phone),
        hint: [
          formatWhatsAppNumber(number.phone),
          number.unread ? `${number.unread} unread` : "",
          number.status === "disconnected" ? "disconnected" : isNotLinked(number) ? "not linked yet" : "",
        ]
          .filter(Boolean)
          .join(" · "),
      })),
    ],
    [live],
  );

  const disconnected = live.filter((number) => number.status === "disconnected");
  /** Saved here, but WhatsApp has not linked them to its API: nothing arrives. */
  const notLinked = live.filter(isNotLinked);
  /** No WhatsApp message can reach the server at all, whatever each number says. */
  const cannotReceive = config !== null && !config.webhook_ready;

  // ---- nothing connected ------------------------------------------------- //
  if (numbersLoaded && live.length === 0) {
    return (
      <div className={styles.root}>
        <div className={styles.vacant}>
          <span className={styles.vacantIcon}><Smartphone size={26} aria-hidden="true" /></span>
          <h1>No WhatsApp number is connected yet</h1>
          {canManage ? (
            <>
              <p>
                Connect a staff member&apos;s WhatsApp Business app and their chats appear here. They keep using
                WhatsApp on their phone exactly as before.
              </p>
              <button type="button" className="ds-primary-btn" onClick={() => setShowNumbers(true)}>
                <Settings2 size={15} aria-hidden="true" /> Connect a number
              </button>
            </>
          ) : (
            <p>
              An administrator connects WhatsApp numbers and chooses who can read each one. Once one is shared with
              you, its chats appear here.
            </p>
          )}
          {chatsError && <p className={styles.vacantError}>{chatsError}</p>}
        </div>
        {showNumbers && config && (
          <InboxNumbersDialog
            config={config}
            numbers={numbers}
            onClose={() => setShowNumbers(false)}
            onChanged={() => {
              setNumbersKey((key) => key + 1);
              setChatsKey((key) => key + 1);
            }}
            onToast={onToast}
          />
        )}
      </div>
    );
  }

  return (
    <div className={`${styles.root} ${selected ? styles.hasChat : ""} ${selected && showDetails ? styles.hasDetails : ""}`}>
      {/* ── Chats ─────────────────────────────────────────────────────────── */}
      <section className={styles.listPane} aria-label="Chats">
        <header className={styles.listHead}>
          <div className={styles.titleRow}>
            <h1 className={styles.title}>Inbox</h1>
            {canManage && (
              <button type="button" className="ds-ghost-btn is-sm" onClick={() => setShowNumbers(true)}>
                <Settings2 size={14} aria-hidden="true" /> Numbers
              </button>
            )}
          </div>
          {live.length > 1 && (
            <Select size="sm" ariaLabel="WhatsApp number" value={numberFilter} options={numberOptions} onChange={chooseNumber} />
          )}
          <label className={styles.search}>
            <Search size={14} aria-hidden="true" />
            <input
              type="search"
              value={query}
              placeholder="Search by name or number"
              aria-label="Search chats"
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>
          <div className={styles.views} role="group" aria-label="Which chats to show">
            {VIEWS.map((entry) => (
              <button
                key={entry.id}
                type="button"
                className={`${styles.view} ${view === entry.id ? styles.viewOn : ""}`}
                aria-pressed={view === entry.id}
                onClick={() => chooseView(entry.id)}
              >
                {entry.label}
              </button>
            ))}
          </div>
        </header>

        {cannotReceive && (
          <p className={styles.listWarn} role="status">
            <TriangleAlert size={14} aria-hidden="true" />
            <span>
              WhatsApp messages are not reaching the CRM at the moment, so new chats will not appear here.{" "}
              {canManage ? "Open Numbers to see what is missing." : "An administrator has to finish the setup."}
            </span>
          </p>
        )}
        {disconnected.length > 0 && (
          <p className={styles.listWarn} role="status">
            <TriangleAlert size={14} aria-hidden="true" />
            <span>
              {disconnected.map((number) => number.label || formatWhatsAppNumber(number.phone)).join(", ")}{" "}
              {disconnected.length === 1 ? "is" : "are"} disconnected. New messages on {disconnected.length === 1 ? "it" : "them"} are not arriving.
            </span>
          </p>
        )}
        {notLinked.length > 0 && (
          <p className={styles.listWarn} role="status">
            <TriangleAlert size={14} aria-hidden="true" />
            <span>
              {notLinked.map((number) => number.label || formatWhatsAppNumber(number.phone)).join(", ")}{" "}
              {notLinked.length === 1 ? "is" : "are"} not linked to WhatsApp yet, so {notLinked.length === 1 ? "its" : "their"} chats
              are not arriving. {canManage ? "Open Numbers to see what to do." : "An administrator can fix this under Numbers."}
            </span>
          </p>
        )}

        <div className={`${styles.chats} ${chatsLoading && chats.length ? styles.stale : ""}`}>
          {chatsLoading && !chats.length ? (
            <p className={styles.listNote}><Loader2 size={15} className="icon-spin" aria-hidden="true" /> Loading chats…</p>
          ) : chatsError && !chats.length ? (
            <div className={styles.listNote}>
              <span>{chatsError}</span>
              <button type="button" className="ds-ghost-btn is-sm" onClick={() => { setChatsLoading(true); setChatsKey((key) => key + 1); }}>
                Try again
              </button>
            </div>
          ) : !chats.length ? (
            <p className={styles.listNote}>{search ? `Nothing matches “${search}”.` : EMPTY_VIEW[view]}</p>
          ) : (
            <ul className={styles.chatList}>
              {chats.map((chat) => {
                const last = chat.last_message;
                const others = chat.assigned_to && chat.assigned_to !== user.id ? chat.assigned_name : "";
                return (
                  <li key={chat.id}>
                    <button
                      type="button"
                      className={`${styles.chat} ${chat.id === selectedId ? styles.chatOn : ""} ${chat.unread_count ? styles.chatUnread : ""}`}
                      aria-current={chat.id === selectedId ? "true" : undefined}
                      onClick={() => open(chat)}
                    >
                      <span className={styles.avatar} aria-hidden="true">{initialsOf(chat.name, "#")}</span>
                      <span className={styles.chatBody}>
                        <span className={styles.chatTop}>
                          <span className={styles.chatName}>{chat.name}</span>
                          <time className={styles.chatWhen} dateTime={chat.last_message_at ?? undefined}>
                            {whenOf(chat.last_message_at, now)}
                          </time>
                        </span>
                        <span className={styles.chatMid}>
                          <span className={styles.preview}>
                            {last?.direction === "out" && <ArrowUpRight size={13} aria-label="Sent" />}
                            {last?.text || "No messages yet"}
                          </span>
                          {chat.unread_count > 0 && (
                            <span className={styles.unread} aria-label={`${chat.unread_count} unread`}>
                              {chat.unread_count > 99 ? "99+" : chat.unread_count}
                            </span>
                          )}
                        </span>
                        {(showNumberOnRows || others || !chat.assigned_to) && (
                          <span className={styles.chatTags}>
                            {showNumberOnRows && <span className={styles.tag}>{chat.number_label}</span>}
                            {others && <span className={styles.tag}>{others}</span>}
                            {!chat.assigned_to && chat.status !== "closed" && <span className={`${styles.tag} ${styles.tagOpen}`}>Unassigned</span>}
                          </span>
                        )}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
          {hasMore && (
            <button type="button" className={styles.more} disabled={loadingMore} onClick={loadMore}>
              {loadingMore && <Loader2 size={13} className="icon-spin" aria-hidden="true" />}
              {loadingMore ? "Loading…" : "Show more chats"}
            </button>
          )}
        </div>
      </section>

      {/* ── Conversation ──────────────────────────────────────────────────── */}
      <section className={styles.threadPane} aria-label="Conversation">
        {selected ? (
          <>
            <header className={styles.threadHead}>
              <button type="button" className={`${styles.iconBtn} ${styles.back}`} aria-label="Back to chats" onClick={() => setSelected(null)}>
                <ChevronLeft size={18} />
              </button>
              <span className={styles.avatar} aria-hidden="true">{initialsOf(selected.name, "#")}</span>
              <span className={styles.who}>
                <strong>{selected.name}</strong>
                <span>
                  {[selected.phone && formatWhatsAppNumber(selected.phone), `on ${selected.number_label || "WhatsApp"}`]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
              </span>
              {selected.candidate && onOpenCandidate && (
                <button type="button" className="ds-ghost-btn is-sm" onClick={() => onOpenCandidate(selected.candidate!.id)}>
                  Open profile
                </button>
              )}
              <button
                type="button"
                className={`${styles.iconBtn} ${showDetails ? styles.iconBtnOn : ""}`}
                aria-label={showDetails ? "Hide details" : "Show details"}
                aria-pressed={showDetails}
                onClick={() => setShowDetails((shown) => !shown)}
              >
                <PanelRight size={17} />
              </button>
            </header>
            {selectedNumber?.status === "disconnected" && (
              <p className={styles.threadWarn} role="status">
                <TriangleAlert size={14} aria-hidden="true" />
                <span>
                  This number is disconnected
                  {selectedNumber.disconnect_reason ? `: ${disconnectReasonText(selectedNumber.disconnect_reason)}` : ""}.
                  What is here is what arrived before that.
                </span>
              </p>
            )}
            <InboxThread key={selected.id} chat={selected} onToast={onToast} onChatStale={refreshSelected} />
          </>
        ) : (
          <div className={styles.idle}>
            <MessagesSquare size={30} aria-hidden="true" />
            <p>Choose a chat to read it.</p>
          </div>
        )}
      </section>

      {/* ── Who it is ─────────────────────────────────────────────────────── */}
      {selected && showDetails && (
        <InboxDetails
          key={selected.id}
          chat={selected}
          number={selectedNumber}
          candidates={candidates}
          busy={busy}
          onAssign={(userId) => change(updateInboxChat(selected.id, { assigned_to: userId }), "Could not assign the chat.")}
          onStatus={(status) => change(updateInboxChat(selected.id, { status }), "Could not update the chat.")}
          onLink={(candidateId) => change(linkInboxCandidate(selected.id, candidateId), "Could not link the candidate.")}
          onOpenCandidate={onOpenCandidate}
          onClose={() => setShowDetails(false)}
        />
      )}

      {showNumbers && config && (
        <InboxNumbersDialog
          config={config}
          numbers={numbers}
          onClose={() => setShowNumbers(false)}
          onChanged={() => {
            setNumbersKey((key) => key + 1);
            setChatsKey((key) => key + 1);
          }}
          onToast={onToast}
        />
      )}
    </div>
  );
}
