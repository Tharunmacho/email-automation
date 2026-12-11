"""The bot's earlier messages, brought into the chats the inbox already holds.

The WhatsApp bot hands the inbox a copy of each message it sends on one of the
inbox's numbers as it sends it (`events._bot_echoes`, `sent.py`). That began
on 11 December 2026. What the bot sent before then never reached the inbox: a
chat on one of its numbers showed what the person wrote and none of the bot's
answers, and an agent's chat none of the job orders the agent was answering.

The bot keeps both, and this module asks it for them, one person at a time
(`GET /api/inbox-history/<wa_id>` on the bot, under the key the CRM already
uses for it):

* its conversation with the person: every reply that reached WhatsApp, and
  the ids and times of what the person sent;
* every job order it sent the person as an agent (kept by the bot for 90 days),
  with the number it left from.

Each is filed as the copy would have filed it: as the bot's message, once
(by WhatsApp's id, so a message the copy already brought in, or one handed
over twice, is kept once), and with any delivery report that came in for it
before it did. Quietly as well: nobody is notified and nothing is marked
unread, and a job order neither lists a chat nor moves it up the list.

Which chat a reply belongs in. A job order says which number it left from. The
bot's conversation does not: it keeps one per person, across every number the
person wrote to, and answers from the number their latest message came in on.
So a reply goes in the chat that holds the person's latest message before it,
when the inbox has that message. A reply to a message the inbox never received
(on a number it does not read, or from before it read it) is left out, as the
message it answered is.

Every chat on the bot's numbers is done once (`bot_history_at`), a few people
per sweep, so a long list is worked through in the background. A chat that
appears later is done when it appears. A bot that does not answer, or one too
old to have the route, is asked again later; nothing is marked done meanwhile.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import timedelta
from typing import Optional

from app import staff_whatsapp
from app.config import settings
from app.inbox import events, store
from app.logging_config import get_logger

log = get_logger(__name__)

HISTORY_PATH = "/api/inbox-history"
#: People asked about per sweep. A sweep runs every 30 seconds.
PEOPLE_PER_ROUND = 5
#: How long the bot's list of its numbers is used before it is asked again.
LINES_KEPT_FOR = timedelta(hours=1)
#: How soon a bot that did not answer, or did not have the route, is asked again.
RETRY_AFTER = timedelta(minutes=10)
#: How long a sweep holds the chats it is working on, so another sweep leaves them alone.
CLAIM_FOR = timedelta(minutes=10)
#: The record in `wa_relay` that keeps the bot's numbers. Not "bot": that one says a bot exists.
LINES_ID = "bot_history"

#: Until when there is nothing to do, in this process. A round that finds no chat waiting skips the next few.
_idle_until = 0.0
IDLE_FOR_SECONDS = 600


class BotHistoryError(RuntimeError):
    """The bot could not be asked, or did not answer."""


def _get(path: str) -> Optional[dict]:
    """One read from the bot's API. None when the bot has no such route (404)."""
    url = f"{settings.wa_bot_url.rstrip('/')}{path}"
    request = urllib.request.Request(
        url,
        method="GET",
        headers={
            "X-Api-Key": settings.wa_bot_api_key,
            "Accept": "application/json",
            "User-Agent": staff_whatsapp.USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=settings.wa_bot_timeout_seconds) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise BotHistoryError(f"the bot answered HTTP {err.code}") from err
    except Exception as err:  # noqa: BLE001 - unreachable, slow or not JSON: all mean "later"
        raise BotHistoryError(f"could not reach the bot: {type(err).__name__}") from err
    if not isinstance(payload, dict):
        raise BotHistoryError("the bot's answer was not an object")
    return payload


def bot_lines() -> list[str]:
    """The numbers the bot sends from, as it last said. Empty when it cannot say yet."""
    current = store.now()
    row = store.relay().find_one({"_id": LINES_ID}) or {}
    due = store.as_utc(row.get("due_at"))
    if due and due > current:
        return [str(line) for line in row.get("lines") or []]
    try:
        found = _get(HISTORY_PATH)
    except BotHistoryError as err:
        log.info("Could not ask the WhatsApp bot which numbers it sends from: %s", err)
        found = None
    if found is None:
        # A bot that cannot be reached, or one too old to say: keep what it said before, and ask again soon.
        store.relay().update_one({"_id": LINES_ID}, {"$set": {"due_at": current + RETRY_AFTER}}, upsert=True)
        return [str(line) for line in row.get("lines") or []]
    lines = sorted({str(line) for line in found.get("lines") or [] if str(line).isdigit()})
    store.relay().update_one(
        {"_id": LINES_ID},
        {"$set": {"lines": lines, "asked_at": current, "due_at": current + LINES_KEPT_FOR}},
        upsert=True,
    )
    return lines


def fetch(wa_id: str) -> dict:
    """What the bot sent this person, and when they wrote. Raises `BotHistoryError` when it cannot say."""
    found = _get(f"{HISTORY_PATH}/{urllib.parse.quote(wa_id, safe='')}")
    if found is None:
        raise BotHistoryError("the bot has no inbox history route")
    if not isinstance(found.get("messages"), list):
        raise BotHistoryError("the bot's answer has no messages")
    return found


def _waiting(current) -> dict:
    return {"$or": [{"bot_history_due": {"$exists": False}}, {"bot_history_due": {"$lte": current}}]}


def backfill(limit: int = PEOPLE_PER_ROUND) -> int:
    """Bring in the bot's earlier messages for a few more people. Returns how many messages were filed."""
    global _idle_until
    if not staff_whatsapp.relay_enabled() or time.monotonic() < _idle_until:
        return 0
    lines = bot_lines()
    numbers = {
        row["_id"]: row
        for row in store.numbers().find({"_id": {"$in": lines}, "status": {"$ne": store.STATUS_REMOVED}})
    } if lines else {}
    if not numbers:
        _idle_until = time.monotonic() + IDLE_FOR_SECONDS
        return 0

    current = store.now()
    open_chats = {"phone_number_id": {"$in": list(numbers)}, "bot_history_at": {"$exists": False}}
    people: list[str] = []
    for row in store.chats().find({**open_chats, "wa_id": {"$exists": True}, **_waiting(current)}, {"wa_id": 1}):
        if row.get("wa_id") and row["wa_id"] not in people:
            people.append(row["wa_id"])
            if len(people) >= limit:
                break
    if not people:
        _idle_until = time.monotonic() + IDLE_FOR_SECONDS
        return 0

    filed = 0
    for wa_id in people:
        theirs = {**open_chats, "wa_id": wa_id}
        claimed = store.chats().update_many(
            {**theirs, **_waiting(current)}, {"$set": {"bot_history_due": current + CLAIM_FOR}},
        )
        if not claimed.modified_count:
            continue  # another sweep has them
        try:
            history = fetch(wa_id)
        except BotHistoryError as err:
            store.chats().update_many(theirs, {"$set": {"bot_history_due": store.now() + RETRY_AFTER}})
            log.info("The WhatsApp bot's earlier messages could not be read now: %s", err)
            break  # the rest wait for a later round
        filed += file_history(wa_id, numbers, history)
        store.chats().update_many(
            theirs, {"$set": {"bot_history_at": store.now()}, "$unset": {"bot_history_due": ""}},
        )
    if filed:
        log.info("Filed %d earlier WhatsApp bot message(s) for %d people", filed, len(people))
    return filed


def _moment(item: dict) -> float:
    try:
        return float(item.get("timestamp"))
    except (TypeError, ValueError):
        return 0.0


def file_history(wa_id: str, numbers: dict[str, dict], history: dict) -> int:
    """File what the bot sent one person in their chats on the bot's numbers. Returns how many were new."""
    items = sorted(
        (item for item in history.get("messages") or [] if isinstance(item, dict) and item.get("id")),
        key=_moment,
    )
    chats = {
        chat["_id"]: chat
        for chat in store.chats().find({"wa_id": wa_id, "phone_number_id": {"$in": list(numbers)}})
    }
    received = [str(item["id"]) for item in items if item.get("direction") == "in"]
    held_in = {
        row["wamid"]: row["chat_id"]
        for row in store.messages().find({"wamid": {"$in": received}}, {"wamid": 1, "chat_id": 1})
    } if received else {}

    sequence = events._Sequence(time.time_ns())
    found: dict[str, list[dict]] = defaultdict(list)
    answering: Optional[str] = None  # the chat holding the person's latest message so far
    for item in items:
        if item.get("direction") == "in":
            answering = held_in.get(str(item["id"]))
            continue
        if item.get("direction") != "out":
            continue
        line = str(item.get("line") or "")
        chat = chats.get(store.chat_id(line, wa_id) if line else answering or "")
        if not chat:
            continue
        echo = {key: value for key, value in item.items() if key not in ("direction", "line")}
        number = numbers[chat["phone_number_id"]]
        found[chat["_id"]].append(
            events._message_doc(number, chat, echo, direction="out", origin="bot", seq=sequence.take())
        )

    filed = 0
    for chat_id, docs in found.items():
        already = {
            row["wamid"]
            for row in store.messages().find({"wamid": {"$in": [doc["wamid"] for doc in docs]}}, {"wamid": 1})
        }
        new = [doc for doc in docs if doc["wamid"] not in already]
        if not new:
            continue
        number = numbers[chats[chat_id]["phone_number_id"]]
        kept = [doc for doc in new if events._insert(doc)]
        for doc in kept:
            events.apply_orphan_status(number, doc)
        events.refresh_last(chat_id)
        # Open screens place them; a chat nobody can see yet is not put on anyone's screen.
        if events._listed(chat_id):
            for doc in kept:
                events.emit_message(number, store.messages().find_one({"_id": doc["_id"]}) or doc, live=False)
        filed += len(kept)
    return filed
