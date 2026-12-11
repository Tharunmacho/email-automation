"""The calls the inbox makes to Meta's Graph API.

Every one is a plain function over `_request`, so a test replaces that one
function and nothing here reaches the network. Tokens are passed in by the
caller and never logged; an error carries Meta's own code and message, which is
what a recruiter is shown when a message fails.
"""
from __future__ import annotations

from typing import Optional

import httpx

from app.config import settings
from app.logging_config import get_logger

log = get_logger(__name__)


class GraphError(RuntimeError):
    """Meta refused, or could not be reached."""

    def __init__(self, message: str, *, code: Optional[int] = None, status: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


def _base() -> str:
    return f"https://graph.facebook.com/{settings.whatsapp_graph_version}"


def _request(
    method: str,
    path: str,
    *,
    token: Optional[str] = None,
    params: Optional[dict] = None,
    json: Optional[dict] = None,
) -> dict:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = httpx.request(
            method,
            f"{_base()}/{path.lstrip('/')}",
            params=params,
            json=json,
            headers=headers,
            timeout=settings.whatsapp_graph_timeout_seconds,
        )
    except httpx.HTTPError as err:
        raise GraphError(f"Could not reach Meta: {type(err).__name__}") from err
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
        error = body.get("error") if isinstance(body, dict) else None
        error = error if isinstance(error, dict) else {}
        detail = (error.get("error_data") or {}).get("details") if isinstance(error.get("error_data"), dict) else None
        raise GraphError(
            detail or error.get("message") or f"Meta answered {response.status_code}",
            code=error.get("code"),
            status=response.status_code,
        )
    return body if isinstance(body, dict) else {}


# --------------------------------------------------------------------------- #
#  Connecting a number
# --------------------------------------------------------------------------- #
def exchange_code(code: str) -> str:
    """Turn the one-time code Embedded Signup returned into that business's token."""
    body = _request(
        "GET",
        "oauth/access_token",
        params={
            "client_id": settings.whatsapp_app_id,
            "client_secret": settings.whatsapp_app_secret,
            "code": code,
        },
    )
    token = body.get("access_token")
    if not token:
        raise GraphError("Meta did not return a token for this sign-up")
    return token


def token_app_id(token: str) -> str:
    """The Meta app a token was issued for: the app `subscribed_apps` acts on."""
    body = _request("GET", "app", token=token, params={"fields": "id"})
    return str(body.get("id") or "")


def subscribe_app(waba_id: str, token: str) -> None:
    """Ask Meta to send this account's webhooks to our app."""
    _request("POST", f"{waba_id}/subscribed_apps", token=token)


def unsubscribe_app(waba_id: str, token: str) -> None:
    """Stop Meta sending this account's webhooks to our app."""
    _request("DELETE", f"{waba_id}/subscribed_apps", token=token)


def subscribed_app_ids(waba_id: str, token: str) -> list[str]:
    """The Meta apps already receiving this account's webhooks."""
    body = _request("GET", f"{waba_id}/subscribed_apps", token=token)
    found = []
    for row in body.get("data") or []:
        app = row.get("whatsapp_business_api_data") if isinstance(row, dict) else None
        if isinstance(app, dict) and app.get("id"):
            found.append(str(app["id"]))
    return found


def set_number_webhook(phone_number_id: str, token: str, url: str, verify_token: str) -> None:
    """Send one number's webhooks to `url` instead of the app's own callback.

    Meta checks the address first (the same `hub.challenge` exchange as for the
    app's callback), so this fails when the URL is not reachable from Meta or
    the verify token is not the one this API answers to.
    """
    _request(
        "POST",
        phone_number_id,
        token=token,
        json={"webhook_configuration": {"override_callback_uri": url, "verify_token": verify_token}},
    )


def clear_number_webhook(phone_number_id: str, token: str) -> None:
    """Give a number's webhooks back to the app's own callback."""
    _request("POST", phone_number_id, token=token, json={"webhook_configuration": {"override_callback_uri": ""}})


_PHONE_FIELDS = "id,display_phone_number,verified_name,platform_type,is_on_biz_app,code_verification_status"


def phone_info(phone_number_id: str, token: str) -> dict:
    return _request("GET", phone_number_id, token=token, params={"fields": _PHONE_FIELDS})


def waba_phone_numbers(waba_id: str, token: str) -> list[dict]:
    body = _request("GET", f"{waba_id}/phone_numbers", token=token, params={"fields": _PHONE_FIELDS})
    rows = body.get("data")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def request_sync(phone_number_id: str, token: str, sync_type: str) -> str:
    """Ask a Business-app number for its contacts (`smb_app_state_sync`) or chats (`history`).

    Each may be asked for once per connection, and only in the first 24 hours.
    """
    body = _request(
        "POST",
        f"{phone_number_id}/smb_app_data",
        token=token,
        json={"messaging_product": "whatsapp", "sync_type": sync_type},
    )
    return str(body.get("request_id") or "")


# --------------------------------------------------------------------------- #
#  Messages
# --------------------------------------------------------------------------- #
def send_text(phone_number_id: str, token: str, to: str, body: str, reply_to: Optional[str] = None) -> str:
    """Send a free-text message; returns WhatsApp's id for it."""
    payload: dict = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"body": body, "preview_url": True},
    }
    if reply_to:
        payload["context"] = {"message_id": reply_to}
    answer = _request("POST", f"{phone_number_id}/messages", token=token, json=payload)
    sent = answer.get("messages")
    wamid = sent[0].get("id") if isinstance(sent, list) and sent and isinstance(sent[0], dict) else None
    if not wamid:
        raise GraphError("Meta accepted the message but returned no id for it")
    return wamid


def message_templates(waba_id: str, token: str, name: str) -> list[dict]:
    """An account's templates whose name contains `name`, with their wording.

    Meta's `name` is a search, not a lookup, so the caller picks the one it
    meant. Each row carries `name`, `language` and `components`: the header,
    body, footer and buttons as they were approved, gaps and all.
    """
    body = _request(
        "GET",
        f"{waba_id}/message_templates",
        token=token,
        params={"name": name, "fields": "name,language,status,parameter_format,components", "limit": 100},
    )
    rows = body.get("data")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


# --------------------------------------------------------------------------- #
#  Media
# --------------------------------------------------------------------------- #
def media_info(media_id: str, token: str) -> dict:
    """Where a photo, document or voice note can be fetched from, for a few minutes."""
    return _request("GET", media_id, token=token)


def media_bytes(url: str, token: str, max_bytes: int) -> bytes:
    """The file itself. Refuses one larger than `max_bytes` without holding it all."""
    try:
        with httpx.stream(
            "GET",
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=settings.whatsapp_graph_timeout_seconds * 3,
            follow_redirects=True,
        ) as response:
            if response.status_code >= 400:
                raise GraphError(f"Meta answered {response.status_code} for the file", status=response.status_code)
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise GraphError("The file is larger than the inbox stores", code=-1)
                chunks.append(chunk)
            return b"".join(chunks)
    except httpx.HTTPError as err:
        raise GraphError(f"Could not download the file: {type(err).__name__}") from err
