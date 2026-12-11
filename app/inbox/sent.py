"""What a message the WhatsApp bot sent said.

Meta tells an app what became of its own messages (sent, delivered, read,
failed) and never what was in them. So the bot hands the inbox every message it
sends on a number the inbox reads, as the request it made to Meta, and this
module turns that request into what the person at the other end saw.

A request is not shaped like a delivery:

* its buttons and list rows are the choices offered, not the one that was tapped;
* a template is a name and the values for its gaps. The words are Meta's, so
  they are asked for once per template and kept (`wording`). Until Meta has
  said, the message is shown as the template's name and its values;
* a file can be an address instead of an upload, with nothing to fetch.
"""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Callable, Optional

from app.inbox import graph, store
from app.logging_config import get_logger

log = get_logger(__name__)

MEDIA_TYPES = ("image", "video", "audio", "document", "sticker")

MAX_TEXT = 8000
MAX_CHOICES = 24
MAX_CHOICE = 120

#: How long Meta's wording of a template is used before it is asked for again.
#: A template can be edited at Meta, an approved one once a day.
WORDING_KEPT_FOR = timedelta(hours=12)
#: How soon Meta is asked again after it could not say.
WORDING_RETRY_AFTER = timedelta(minutes=30)


def content(number: dict, message: dict, received: Callable[[dict], dict]) -> dict:
    """The parts of a sent message the inbox keeps.

    `received` reads a message shaped like a delivery. Plain words, an uploaded
    file, a place and a contact card read the same either way, so those are
    left to it.
    """
    kind = message.get("type")
    body = message.get(kind) if isinstance(kind, str) and isinstance(message.get(kind), dict) else {}
    if kind == "interactive":
        found = {"type": "interactive", **_offered(body)}
    elif kind == "template":
        found = {"type": "template", **_template(number, body)}
    elif kind in MEDIA_TYPES and not body.get("id"):
        found = {"type": kind, "text": _lines(body.get("caption"), body.get("link"))[:MAX_TEXT]}
    else:
        found = received(message)

    # A request quotes an earlier message as `message_id`; a delivery, as `id`.
    quoted = message.get("context")
    if isinstance(quoted, dict) and (quoted.get("message_id") or quoted.get("id")):
        found["context_id"] = quoted.get("message_id") or quoted.get("id")
    return found


def _lines(*parts) -> str:
    return "\n".join(str(part).strip() for part in parts if part and str(part).strip())


def _short(value) -> str:
    return str(value or "").strip()[:MAX_CHOICE]


def _words(part) -> str:
    return str(part.get("text") or "").strip() if isinstance(part, dict) else ""


# --------------------------------------------------------------------------- #
#  Buttons and lists
# --------------------------------------------------------------------------- #
def _offered(body: dict) -> dict:
    """An interactive message as it was sent: its words, and the choices under them."""
    header = body.get("header") if isinstance(body.get("header"), dict) else {}
    paragraphs = [
        _words(header) if header.get("type") in (None, "text") else "",
        _words(body.get("body")),
        _words(body.get("footer")),
    ]
    action = body.get("action") if isinstance(body.get("action"), dict) else {}
    choices: list[str] = []
    for button in action.get("buttons") or []:
        reply = button.get("reply") if isinstance(button, dict) else None
        if isinstance(reply, dict) and _short(reply.get("title")):
            choices.append(_short(reply.get("title")))
    for section in action.get("sections") or []:
        for row in (section.get("rows") if isinstance(section, dict) else None) or []:
            if isinstance(row, dict) and _short(row.get("title")):
                choices.append(_short(row.get("title")))
    parameters = action.get("parameters") if isinstance(action.get("parameters"), dict) else {}
    if _short(parameters.get("display_text")):
        choices.append(_short(parameters.get("display_text")))  # a single link button
    if body.get("type") == "location_request_message":
        choices.append("Send location")

    found: dict = {"text": "\n\n".join(part for part in paragraphs if part)[:MAX_TEXT]}
    if choices:
        found["choices"] = choices[:MAX_CHOICES]
    return found


# --------------------------------------------------------------------------- #
#  Templates
# --------------------------------------------------------------------------- #
def _template(number: dict, body: dict) -> dict:
    name = str(body.get("name") or "").strip()
    language = body.get("language")
    code = str((language.get("code") if isinstance(language, dict) else language) or "").strip()
    values = _values(body.get("components"))

    text = ""
    choices: list[str] = []
    try:
        found = wording(number, name, code)
        if found:
            text, choices = _written(found, values)
    except Exception as err:  # noqa: BLE001 - a template that cannot be read is still shown, by its values
        log.warning("Could not read the wording of WhatsApp template %s: %s: %s", name, type(err).__name__, err)
    if not text:
        text = _lines(
            f"Template: {name}" if name else "Template",
            *(value["text"] for value in values["header"] + values["body"]),
        )

    found_parts: dict = {"text": text[:MAX_TEXT], "template": {"name": name, "language": code}}
    if choices:
        found_parts["choices"] = choices
    return found_parts


def _value(parameter: dict) -> str:
    kind = parameter.get("type")
    if kind == "text":
        return str(parameter.get("text") or "")
    inner = parameter.get(kind) if isinstance(kind, str) and isinstance(parameter.get(kind), dict) else {}
    if kind in ("currency", "date_time"):
        return str(inner.get("fallback_value") or "")
    if kind in ("image", "video", "document"):
        return str(inner.get("link") or inner.get("filename") or "")
    if kind == "location":
        return ", ".join(str(part) for part in (inner.get("name"), inner.get("address")) if part)
    return ""


def _values(components) -> dict[str, list[dict]]:
    """The values a request gives for a template's gaps, by the part they belong to."""
    found: dict[str, list[dict]] = {"header": [], "body": []}
    for part in components if isinstance(components, list) else []:
        if not isinstance(part, dict):
            continue
        where = str(part.get("type") or "").lower()
        if where not in found:
            continue
        for parameter in part.get("parameters") or []:
            if isinstance(parameter, dict):
                found[where].append({
                    "text": _value(parameter).strip(),
                    "name": str(parameter.get("parameter_name") or ""),
                })
    return found


_GAP = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def _fill(text, values: list[dict]) -> str:
    """Meta's words with this send's values in the gaps. A gap nothing fills is left as written."""
    by_place = {str(place): value["text"] for place, value in enumerate(values, start=1)}
    by_name = {value["name"]: value["text"] for value in values if value["name"]}

    def filled(gap: re.Match) -> str:
        key = gap.group(1)
        if key in by_name:
            return by_name[key]
        return by_place.get(key, gap.group(0))

    return _GAP.sub(filled, str(text or ""))


def _written(found: dict, values: dict[str, list[dict]]) -> tuple[str, list[str]]:
    """A template as it reached the person, and the buttons under it."""
    paragraphs: list[str] = []
    choices: list[str] = []
    for part in found.get("components") or []:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("type") or "").upper()
        if kind == "HEADER":
            if str(part.get("format") or "TEXT").upper() == "TEXT":
                paragraphs.append(_fill(part.get("text"), values["header"]))
            else:
                # A picture, video or document: the request says where it is.
                paragraphs.extend(value["text"] for value in values["header"][:1])
        elif kind == "BODY":
            paragraphs.append(_fill(part.get("text"), values["body"]))
        elif kind == "FOOTER":
            paragraphs.append(str(part.get("text") or ""))
        elif kind == "BUTTONS":
            for button in part.get("buttons") or []:
                if isinstance(button, dict) and _short(button.get("text")):
                    choices.append(_short(button.get("text")))
    text = "\n\n".join(part.strip() for part in paragraphs if part and part.strip())
    return text, choices[:MAX_CHOICES]


def _pick(rows: list[dict], name: str, language: str) -> Optional[dict]:
    named = [row for row in rows if row.get("name") == name and isinstance(row.get("components"), list)]
    for row in named:
        if str(row.get("language") or "") == language:
            return row
    # A request can say "en" where Meta files the template as "en_US".
    short = language.split("_")[0].lower()
    close = [row for row in named if str(row.get("language") or "").split("_")[0].lower() == short]
    if len(close) == 1:
        return close[0]
    return named[0] if len(named) == 1 else None


def wording(number: dict, name: str, language: str) -> Optional[dict]:
    """Meta's own copy of a template, or None when it cannot be had.

    Asked of Meta with the number's own token, once, and kept: a broadcast is
    one template sent to hundreds of people, and every one of them is the same
    question. An answer Meta would not give is not asked for again straight
    away either.
    """
    waba_id = str(number.get("waba_id") or "")
    if not waba_id or not name:
        return None
    key = f"{waba_id}:{name}:{language}"
    current = store.now()
    kept = store.templates().find_one({"_id": key})
    known = kept if kept and kept.get("components") else None
    if kept:
        asked = store.as_utc(kept.get("asked_at"))
        if asked and asked > current - (WORDING_KEPT_FOR if known else WORDING_RETRY_AFTER):
            return known

    token = store.token_for(number)
    if not token:
        return known
    try:
        match = _pick(graph.message_templates(waba_id, token, name), name, language)
    except graph.GraphError as err:
        log.info("Meta would not give the wording of template %s on %s: %s", name, waba_id, err.message)
        # What was known before is better than nothing, and is not asked about again for a while.
        store.templates().update_one({"_id": key}, {"$set": {"asked_at": current}}, upsert=True)
        return known
    fresh = {
        "asked_at": current,
        "components": match.get("components") if match else None,
        "parameter_format": str(match.get("parameter_format") or "") if match else "",
    }
    store.templates().update_one({"_id": key}, {"$set": fresh}, upsert=True)
    return fresh if fresh["components"] else None
