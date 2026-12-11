"""The PlaceDesk Calls Android app, handed out by the CRM itself.

An administrator uploads each release's signed APK in Settings
(`POST /api/mobile/app`). It is kept in the CRM's file storage, not in the
code, so a new version of the app needs no CRM deploy. The CRM reads the
package name and version out of the file itself and refuses anything that is
not PlaceDesk Calls, or older than what it already hands out.

Phones fetch it without signing in: the CRM shows a QR next to "Link your phone"
(`GET /api/mobile/app/info`), which opens a small install page
(`GET /api/mobile/app`) whose button downloads the newest APK
(`GET /api/mobile/app/download`). The APK alone gives nobody anything: the app
signs in only with a QR from "Link your phone".

All of it is under `/api/mobile/`, the paths phones can reach (for Adira, the
backend's own address, as `crm.adiragroups.com` admits office PCs only).

Also here, because it is the other QR a phone reads off the CRM's screen:
`GET /api/mobile/dial-code`, the code a Call button shows on a computer. A
computer cannot ring anyone, so the number is handed to the phone on the desk:
its camera reads the code and opens the dialler with the number in it.
"""
from __future__ import annotations

import hashlib
import html
import io
import re
import struct
import uuid
import zipfile
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from app import mobile_calls as mobile
from app.api.routes import current_user, require_admin
from app.config import settings
from app.logging_config import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/api/mobile", tags=["mobile"])

RELEASES = "mobile_app_releases"
#: The app's Android package name: an APK with any other is not PlaceDesk Calls.
PACKAGE = "com.placedesk.calls"
MAX_APK_BYTES = 150 * 1024 * 1024
APK_TYPE = "application/vnd.android.package-archive"
#: A host, with an optional port: all the QR may point at.
_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::\d{1,5})?$")
#: The install page loads nothing: its style and icons are inline.
_PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'",
    "Referrer-Policy": "no-referrer",
}


def _releases():
    # Through mobile_calls, so tests that point it at an in-memory database cover this too.
    return mobile.get_db()[RELEASES]


def _storage(name: str | None = None):
    from app.storage.factory import get_storage_backend

    return get_storage_backend(name)


def _segno():
    """The QR library, imported here so the CRM still starts on a server without it."""
    try:
        import segno
    except ImportError:
        return None
    return segno


# --------------------------------------------------------------------------- #
#  Reading the APK
# --------------------------------------------------------------------------- #
class NotTheApp(ValueError):
    """The upload is not a PlaceDesk Calls APK; the message says why, for the admin."""


def _manifest_strings(data: bytes) -> list[str]:
    """The string pool of Android's binary XML (the compiled AndroidManifest.xml)."""
    if len(data) < 8 or struct.unpack_from("<H", data, 0)[0] != 0x0003:
        raise NotTheApp("The file's AndroidManifest.xml is not a compiled Android manifest.")
    pos = struct.unpack_from("<H", data, 2)[0]
    kind, header, size = struct.unpack_from("<HHI", data, pos)
    if kind != 0x0001:
        raise NotTheApp("The file's AndroidManifest.xml has no string table.")
    count, _styles, flags, strings_start, _ = struct.unpack_from("<IIIII", data, pos + 8)
    utf8 = bool(flags & 0x100)
    offsets = struct.unpack_from(f"<{count}I", data, pos + header)
    base = pos + strings_start
    out = []
    for offset in offsets:
        at = base + offset
        if utf8:
            # Two lengths, each one byte or two: characters, then bytes.
            for _ in range(2):
                n = data[at]
                at += 1
                if n & 0x80:
                    n = ((n & 0x7F) << 8) | data[at]
                    at += 1
            out.append(data[at:at + n].decode("utf-8", "replace"))
        else:
            n = struct.unpack_from("<H", data, at)[0]
            at += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, at)[0]
                at += 2
            out.append(data[at:at + 2 * n].decode("utf-16-le", "replace"))
    return out


def _manifest_attributes(data: bytes) -> dict[str, object]:
    """The `<manifest>` element's attributes: `package` and `versionName` as text, `versionCode` as a number."""
    strings = _manifest_strings(data)
    pos = struct.unpack_from("<H", data, 2)[0]
    while pos + 8 <= len(data):
        kind, header, size = struct.unpack_from("<HHI", data, pos)
        if size < 8:
            break
        if kind == 0x0102:  # start of an element
            name = struct.unpack_from("<I", data, pos + 20)[0]
            attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, pos + 24)
            if name < len(strings) and strings[name] == "manifest":
                found: dict[str, object] = {}
                for i in range(attr_count):
                    at = pos + header + attr_start + i * attr_size
                    _ns, attr_name, raw, _sz, _res0, data_type, value = struct.unpack_from("<IIIHBBI", data, at)
                    key = strings[attr_name] if attr_name < len(strings) else ""
                    if data_type == 0x03 or raw != 0xFFFFFFFF:  # a string
                        index = raw if raw != 0xFFFFFFFF else value
                        found[key] = strings[index] if index < len(strings) else ""
                    elif data_type in (0x10, 0x11):  # an int, decimal or hex
                        found[key] = value
                return found
        pos += size
    raise NotTheApp("The file's AndroidManifest.xml has no <manifest> element.")


def read_apk(data: bytes) -> dict:
    """What the CRM needs to know about an uploaded APK; `NotTheApp` when it is not PlaceDesk Calls."""
    if not data.startswith(b"PK\x03\x04"):
        raise NotTheApp("That is not an APK file.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as apk:
            manifest = apk.read("AndroidManifest.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise NotTheApp("That is not an APK file.") from exc
    try:
        found = _manifest_attributes(manifest)
    except (struct.error, IndexError) as exc:
        raise NotTheApp("The file's AndroidManifest.xml could not be read.") from exc
    package = str(found.get("package") or "")
    if package != PACKAGE:
        raise NotTheApp(f"This APK is {package or 'an unknown app'}, not PlaceDesk Calls ({PACKAGE}).")
    version = str(found.get("versionName") or "").strip()
    code = found.get("versionCode")
    if not version or not isinstance(code, int):
        raise NotTheApp("The APK does not say which version it is.")
    return {"version": version, "version_code": code}


# --------------------------------------------------------------------------- #
#  Where phones find it
# --------------------------------------------------------------------------- #
def page_url(request: Request) -> str:
    """The install page's address on this server, as phones reach it.

    `MOBILE_APP_HOST` when the server sets one (always https), so the QR can
    name a friendlier address than the API's without moving the phones' API;
    else `MOBILE_API_HOST`; else the address the web CRM called this API on,
    which for both CRMs is one phones can reach. Empty, and then no QR, when
    that is not a plain host name.
    """
    app_host = (getattr(settings, "mobile_app_host", "") or "").strip().lower()
    host = (app_host or getattr(settings, "mobile_api_host", "") or request.headers.get("host") or "").strip().lower()
    scheme = "https" if app_host else (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip().lower()
    if scheme not in ("http", "https"):
        scheme = "https"
    host = host.removesuffix(":443" if scheme == "https" else ":80")
    if not _HOST.match(host):
        return ""
    return f"{scheme}://{host}/api/mobile/app"


#: The newest APK's bytes, by SHA-256: one copy a server process, however many phones download at once.
_cached: tuple[str, bytes] = ("", b"")


def _apk_bytes(release: dict) -> bytes:
    global _cached
    sha, data = _cached
    if sha != release["sha256"]:
        data = _storage(release.get("storage_backend")).load(release["storage_key"])
        _cached = (release["sha256"], data)
    return data


def _current() -> Optional[dict]:
    return _releases().find_one({}, sort=[("uploaded_at", -1)])


def _file_name(release: dict) -> str:
    return f"PlaceDesk-Calls-{release['version']}.apk"


def _info(release: Optional[dict], request: Request) -> dict:
    url = page_url(request)
    segno = _segno()
    body: dict = {
        "available": release is not None,
        "page_url": url,
        "qr_svg": segno.make(url, error="m").svg_data_uri(scale=5, border=2, dark="#0b1220", light="#ffffff")
        if segno and url else None,
    }
    if release is not None:
        body.update(
            version=release["version"],
            version_code=release["version_code"],
            file_name=_file_name(release),
            size=release["size"],
            sha256=release["sha256"],
            uploaded_at=release["uploaded_at"].isoformat(),
            uploaded_by=release.get("uploaded_by_name") or "",
        )
    return body


@router.get("/app/info")
def app_info(request: Request, user: dict = Depends(current_user)) -> dict:
    """The app the CRM hands out, and the QR that opens its install page, for anyone signed in to the web CRM."""
    return _info(_current(), request)


#: What a Call button may be asked to dial: a phone number as people write one.
_DIALABLE = re.compile(r"^\+?[\d\s().-]{6,40}$")


@router.get("/dial-code")
def dial_code(number: str, user: dict = Depends(current_user)) -> dict:
    """A QR code that opens a phone's dialler on this number, for a Call button pressed on a computer.

    A number written with its country code (a leading +, or more than ten
    digits not starting with the trunk 0) is dialled as one; anything else is
    dialled as written, which on the agency's phones is a local number.
    """
    written = number.strip()
    digits = re.sub(r"\D", "", written)
    if not _DIALABLE.match(written) or not 6 <= len(digits) <= 15:
        raise HTTPException(status_code=422, detail="That is not a phone number.")
    international = written.startswith("+") or (len(digits) > 10 and not digits.startswith("0"))
    tel = f"tel:+{digits}" if international else f"tel:{digits}"
    segno = _segno()
    return {
        "tel": tel,
        "qr_svg": segno.make(tel, error="m").svg_data_uri(scale=6, border=2, dark="#0b1220", light="#ffffff")
        if segno else None,
    }


@router.post("/app")
def upload_app(request: Request, file: UploadFile = File(...), user: dict = Depends(require_admin)) -> dict:
    """A new release of the app, from an administrator. Phones get it from the QR at once."""
    data = file.file.read(MAX_APK_BYTES + 1)
    if len(data) > MAX_APK_BYTES:
        raise HTTPException(status_code=413, detail="The file is larger than 150 MB: that is not the PlaceDesk Calls app.")
    try:
        found = read_apk(data)
    except NotTheApp as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    current = _current()
    if current is not None and found["version_code"] < current["version_code"]:
        raise HTTPException(
            status_code=409,
            detail=f"Version {found['version']} is older than the {current['version']} the CRM hands out now. "
            "Phones with the newer one can't install it over that.",
        )
    sha256 = hashlib.sha256(data).hexdigest()
    key = f"mobile-app/{sha256}.apk"
    backend = settings.storage_backend.lower()
    try:
        _storage(backend).save(key, data, content_type=APK_TYPE)
    except Exception as exc:  # noqa: BLE001 - the admin gets a plain answer, the log the cause
        log.exception("Could not store the app's APK")
        raise HTTPException(status_code=503, detail="Could not store the file. Try again in a moment.") from exc
    release = {
        "_id": uuid.uuid4().hex,
        **found,
        "size": len(data),
        "sha256": sha256,
        "storage_backend": backend,
        "storage_key": key,
        "uploaded_at": mobile._now(),
        "uploaded_by": user["id"],
        "uploaded_by_name": user.get("name") or user.get("email") or "",
    }
    _releases().insert_one(release)
    log.info("PlaceDesk Calls %s uploaded by %s", found["version"], user["id"])
    return _info(release, request)


@router.get("/app/download")
def download_app() -> Response:
    """The newest APK. No sign-in: a phone gets here from the install page before it has the app."""
    release = _current()
    if release is None:
        raise HTTPException(status_code=404, detail="The app has not been uploaded to the CRM yet.")
    try:
        data = _apk_bytes(release)
    except Exception as exc:  # noqa: BLE001
        log.exception("Could not read the app's APK %s", release["storage_key"])
        raise HTTPException(status_code=503, detail="The app could not be read. Try again in a moment.") from exc
    return Response(
        content=data,
        media_type=APK_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{_file_name(release)}"',
            # One address for every version: always ask again.
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/app", response_class=HTMLResponse)
def install_page() -> HTMLResponse:
    """The page the QR opens on a phone: what to tap to download and install the app."""
    release = _current()
    if release is None:
        return HTMLResponse(_page(None), status_code=404, headers=_PAGE_HEADERS)
    return HTMLResponse(_page(release), headers=_PAGE_HEADERS)


_ICON = (
    '<svg viewBox="0 0 108 108" width="72" height="72" aria-hidden="true"><rect width="108" height="108" rx="24" fill="#fff"/>'
    '<g transform="translate(22.18 12.41) scale(0.74)"><circle cx="43" cy="28" r="11" fill="#0077FC"/>'
    '<path d="M20.5 68.4 43 49.7 65.5 68.4" fill="none" stroke="#0077FC" stroke-width="12"/>'
    '<path d="M20.5 90.8 43 72.1 65.5 90.8" fill="none" stroke="#6DB3FF" stroke-width="12"/></g></svg>'
)

_STYLE = """
:root{color-scheme:dark;--bg:#05070C;--surface:#0D1320;--raised:#121A2B;--line:#1C2638;--text:#fff;--muted:#A7B1C2;--faint:#8A94A7;--accent:#0077FC;--accent-text:#8EC5FF;--glow:rgba(0,119,252,.22)}
@media (prefers-color-scheme:light){:root{color-scheme:light;--bg:#F4F6F9;--surface:#fff;--raised:#EEF1F5;--line:#E3E7EE;--text:#0B1220;--muted:#4A5568;--faint:#6B7586;--accent-text:#0B4FB8;--glow:rgba(0,119,252,.12)}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;min-height:100vh;color:var(--text);background:radial-gradient(120% 50% at 50% -10%,var(--glow),transparent 60%),var(--bg);font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif;-webkit-font-smoothing:antialiased}
main{max-width:440px;margin:0 auto;padding:max(36px,env(safe-area-inset-top)) 20px 40px}
.app{display:flex;gap:16px;align-items:center}.app svg{flex:none;border-radius:18px;box-shadow:0 8px 28px rgba(0,119,252,.28)}
h1{font-size:26px;line-height:1.2;margin:0;letter-spacing:-.01em}.meta{color:var(--muted);font-size:14px;margin-top:4px}
.download{display:flex;align-items:center;justify-content:center;gap:10px;margin:28px 0 10px;padding:17px 20px;border-radius:16px;background:var(--accent);color:#fff;font-weight:600;font-size:17px;text-decoration:none;box-shadow:0 10px 30px rgba(0,119,252,.3)}
.download:active{transform:scale(.98)}.note{color:var(--faint);font-size:13px;text-align:center;margin:0 0 28px}
section{background:var(--surface);border:1px solid var(--line);border-radius:18px;padding:18px 18px 6px;margin-bottom:16px}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:0 0 14px;font-weight:600}
ol{margin:0;padding:0;list-style:none;counter-reset:step}ol li{counter-increment:step;position:relative;padding:2px 0 14px 40px}
ol li::before{content:counter(step);position:absolute;left:0;top:0;width:26px;height:26px;border-radius:50%;background:var(--raised);color:var(--accent-text);font-size:13px;font-weight:600;display:grid;place-items:center}
b{font-weight:600}p{margin:0 0 12px;color:var(--muted)}
footer{color:var(--faint);font-size:12px;margin-top:24px;overflow-wrap:anywhere}code{font-family:ui-monospace,Consolas,monospace;font-size:11px}
"""


def _page(release: Optional[dict]) -> str:
    head = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        '<meta name="robots" content="noindex, nofollow"><meta name="theme-color" content="#05070C">'
        f"<title>PlaceDesk Calls for Android</title><style>{_STYLE}</style></head><body><main>"
    )
    if release is None:
        return (
            head + f'<div class="app">{_ICON}<div><h1>PlaceDesk Calls</h1></div></div>'
            "<section style=\"margin-top:28px\"><h2>Not here yet</h2>"
            "<p>The app hasn't been put on the CRM yet. Ask your administrator to upload it in the CRM's Settings.</p></section>"
            "</main></body></html>"
        )
    size = f"{release['size'] / 1_000_000:.1f} MB"
    uploaded = release["uploaded_at"]
    return (
        head
        + f'<div class="app">{_ICON}<div><h1>PlaceDesk Calls</h1>'
        f'<div class="meta">Version {html.escape(release["version"])} · {size} · Android 10 or newer</div></div></div>'
        '<a class="download" href="app/download" download>'
        '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
        'stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 21h14"/></svg>'
        "Download for Android</a>"
        '<p class="note">For staff with an account in the CRM.</p>'
        "<section><h2>Install</h2><ol>"
        "<li>Tap <b>Download for Android</b>. If Chrome warns that the file may be harmful, tap <b>Download anyway</b>.</li>"
        "<li>Open the file when it finishes, from the notification or from <b>Files › Downloads</b>.</li>"
        "<li>If the phone asks, allow your browser to <b>install unknown apps</b>, go back, and tap <b>Install</b>.</li>"
        "<li>If Play Protect says the app is unknown, tap <b>More details › Install anyway</b>.</li>"
        "<li>Open <b>PlaceDesk Calls</b> and scan the QR from <b>Link your phone</b> in the CRM.</li>"
        "</ol></section>"
        "<section><h2>Already have the app?</h2>"
        "<p>Install this version over it, the same way. You stay signed in, and calls waiting on the phone are kept.</p></section>"
        f"<footer>Uploaded {uploaded:%d %B %Y}. SHA-256 of the file: <code>{release['sha256']}</code></footer>"
        "</main></body></html>"
    )
