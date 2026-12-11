"""The one way a message leaves the inbox.

Every reply goes through `send_text`, which is where the rules live: the number
has to be connected, Meta's 24-hour window has to be open, and nobody else may
have answered in the meantime. Putting them in one function is what makes them
true for every caller, present and future.

The message is written down before Meta is asked, as "sending". If Meta
refuses, the row stays, marked failed with Meta's own reason, so the recruiter
sees what happened and can press Retry.
"""
from __future__ import annotations

import time
import uuid
from typing import Optional

from app.inbox import events, graph, store
from app.logging_config import get_logger

log = get_logger(__name__)

MAX_TEXT = 4096


class SendRefused(Exception):
    """The message was not attempted. `code` says why, for the screen to act on."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


_REFUSALS = {
    "number_disconnected": "This WhatsApp number is disconnected. Reconnect it to reply from here.",
    "no_phone_number": "This person hides their phone number, so replies have to go from the phone.",
    "window_not_open": (
        "WhatsApp only lets the inbox reply after this person writes to the number. "
        "Until then, reply from the phone."
    ),
    "window_closed": (
        "It is more than 24 hours since this person last wrote, so WhatsApp will not "
        "accept a reply from the inbox. Reply from the phone."
    ),
}


def _someone_else_replied(chat: dict, sender: dict, seen: Optional[str]) -> Optional[dict]:
    """The reply this sender has not seen yet, if somebody got there first."""
    if seen is None:
        return None
    newest = store.messages().find_one({"chat_id": chat["_id"]}, sort=[("ts", -1), ("seq", -1)])
    if not newest or newest["_id"] == seen or newest["direction"] != "out":
        return None
    if newest.get("origin") == "inbox" and newest.get("sender_user_id") == sender["id"]:
        return None
    return newest


def send_text(
    chat: dict,
    number: dict,
    sender: dict,
    body: str,
    *,
    seen: Optional[str] = None,
) -> dict:
    """Send a free-text reply. Returns the stored message, failed or not.

    `seen` is the newest message the sender's screen was showing. When someone
    else has replied since (from the inbox or from the phone), nothing is sent
    and `SendRefused("someone_replied")` says who, so two people never answer
    the same question twice.
    """
    text = (body or "").strip()
    if not text:
        raise SendRefused("empty", "Type a message first.")
    if len(text) > MAX_TEXT:
        raise SendRefused("too_long", f"WhatsApp accepts up to {MAX_TEXT} characters in one message.")

    state = store.reply_state(chat, number)
    if not state["can_reply"]:
        raise SendRefused(state["reason"], _REFUSALS.get(state["reason"], "This chat cannot be replied to from here."))
    token = store.token_for(number)
    if not token:
        raise SendRefused("number_disconnected", _REFUSALS["number_disconnected"])

    other = _someone_else_replied(chat, sender, seen)
    if other:
        who = "The WhatsApp bot" if other.get("origin") == "bot" else other.get("sender_name") or "Someone"
        where = " from the phone" if other.get("origin") == "phone_app" else ""
        raise SendRefused(
            "someone_replied",
            f"{who} has just replied{where}. Read it before you send yours.",
            message_id=other["_id"],
        )

    message = {
        "_id": uuid.uuid4().hex,
        "agency_id": number.get("agency_id") or store.AGENCY_ID,
        "chat_id": chat["_id"],
        "phone_number_id": number["_id"],
        "direction": "out",
        "origin": "inbox",
        "sender_user_id": sender["id"],
        "sender_name": sender.get("name") or sender.get("email") or "",
        "type": "text",
        "text": text,
        "status": "sending",
        "status_rank": store.STATUS_RANK["sending"],
        "ts": store.now(),
        "seq": time.time_ns(),
        "created_at": store.now(),
    }
    store.messages().insert_one(message)
    return _deliver(message, chat, number, token)


def retry(message: dict, chat: dict, number: dict) -> dict:
    """Send a failed message again, under the same rules as a new one."""
    if message.get("direction") != "out" or message.get("origin") != "inbox" or message.get("status") != "failed":
        raise SendRefused("not_failed", "Only a message that failed can be sent again.")
    state = store.reply_state(chat, number)
    if not state["can_reply"]:
        raise SendRefused(state["reason"], _REFUSALS.get(state["reason"], "This chat cannot be replied to from here."))
    token = store.token_for(number)
    if not token:
        raise SendRefused("number_disconnected", _REFUSALS["number_disconnected"])
    store.messages().update_one(
        {"_id": message["_id"]},
        {"$set": {"status": "sending", "status_rank": store.STATUS_RANK["sending"]}, "$unset": {"error": ""}},
    )
    return _deliver(message, chat, number, token)


def _deliver(message: dict, chat: dict, number: dict, token: str) -> dict:
    try:
        wamid = graph.send_text(number["_id"], token, chat["wa_id"], message["text"])
    except graph.GraphError as err:
        log.info("WhatsApp refused a message on %s: %s", number["_id"], err.message)
        # A dead token fails every send from here on: say so on the number.
        events.note_access_error(number, err)
        store.messages().update_one(
            {"_id": message["_id"]},
            {"$set": {"status": "failed", "status_rank": store.STATUS_RANK["failed"], "error": err.as_dict()}},
        )
    else:
        store.messages().update_one(
            {"_id": message["_id"]},
            {"$set": {"wamid": wamid, "status": "sent", "status_rank": store.STATUS_RANK["sent"]}},
        )
        # "Delivered" can reach the webhook before Meta's answer reaches here.
        events.apply_orphan_status(number, {"wamid": wamid})

    stored = store.messages().find_one({"_id": message["_id"]}) or message
    # Replying is reading: whoever answered has seen what they answered.
    store.chats().update_one({"_id": chat["_id"]}, {"$set": {"unread_count": 0, "status": "open"}})
    events.refresh_last(chat["_id"])
    events.emit_message(number, stored, live=True)
    return stored
