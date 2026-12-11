"""The Android app handed out by the CRM (`app.mobile_app`): upload, QR, install page, download."""
from __future__ import annotations

import io
import struct
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app, current_user  # before the mobile modules: they import from routes
import app.mobile_app as mobile_app
from app.core import security
from app.db.users import UserRepository


# --------------------------------------------------------------------------- #
#  A stand-in APK: a zip whose AndroidManifest.xml is compiled the way aapt2 does it
# --------------------------------------------------------------------------- #
def _string_pool(strings: list[str], utf8: bool) -> bytes:
    body = b""
    offsets = []
    for text in strings:
        offsets.append(len(body))
        if utf8:
            raw = text.encode("utf-8")
            body += bytes([len(text), len(raw)]) + raw + b"\0"
        else:
            body += struct.pack("<H", len(text)) + text.encode("utf-16-le") + b"\0\0"
    body += b"\0" * (-len(body) % 4)
    header = 28
    starts = header + 4 * len(strings)
    size = starts + len(body)
    flags = 0x100 if utf8 else 0
    return struct.pack("<HHIIIIII", 0x0001, header, size, len(strings), 0, flags, starts, 0) + \
        struct.pack(f"<{len(strings)}I", *offsets) + body


def manifest(package="com.placedesk.calls", version="0.3.0", code=3, utf8=False) -> bytes:
    strings = ["versionCode", "versionName", "package", "manifest", "uses-permission"]
    attrs = []
    if package is not None:
        strings.append(package)
        attrs.append((2, len(strings) - 1, 0x03, len(strings) - 1))
    if version is not None:
        strings.append(version)
        attrs.append((1, len(strings) - 1, 0x03, len(strings) - 1))
    if code is not None:
        attrs.append((0, 0xFFFFFFFF, 0x10, code))
    pool = _string_pool(strings, utf8)

    def element(name: int, attributes) -> bytes:
        ext = struct.pack("<IIHHHHHH", 0xFFFFFFFF, name, 20, 20, len(attributes), 0, 0, 0)
        packed = b"".join(
            struct.pack("<IIIHBBI", 0xFFFFFFFF, key, raw, 8, 0, kind, value) for key, raw, kind, value in attributes
        )
        size = 16 + len(ext) + len(packed)
        return struct.pack("<HHIII", 0x0102, 16, size, 1, 0xFFFFFFFF) + ext + packed

    # An element before <manifest> would be unusual, but the reader must look past one.
    chunks = pool + element(4, []) + element(3, attrs)
    return struct.pack("<HHI", 0x0003, 8, 8 + len(chunks)) + chunks


def apk(**kwargs) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("AndroidManifest.xml", manifest(**kwargs))
        archive.writestr("classes.dex", b"dex\n035\0" + bytes(64))
    return out.getvalue()


# --------------------------------------------------------------------------- #
#  Reading the APK
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("utf8", [False, True])
def test_reads_the_version_out_of_the_apk(utf8):
    assert mobile_app.read_apk(apk(version="1.2.10", code=12, utf8=utf8)) == {"version": "1.2.10", "version_code": 12}


@pytest.mark.parametrize("data, says", [
    (b"%PDF-1.7 not an app", "not an APK"),
    (b"PK\x03\x04 cut short", "not an APK"),
    (apk(package="com.whatsapp"), "com.whatsapp, not PlaceDesk Calls"),
    (apk(package=None), "an unknown app, not PlaceDesk Calls"),
    (apk(version=None), "which version"),
    (apk(code=None), "which version"),
])
def test_refuses_anything_but_placedesk_calls(data, says):
    with pytest.raises(mobile_app.NotTheApp, match=says):
        mobile_app.read_apk(data)


def test_refuses_a_zip_without_a_manifest():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("readme.txt", "hello")
    with pytest.raises(mobile_app.NotTheApp, match="not an APK"):
        mobile_app.read_apk(out.getvalue())


def test_refuses_a_manifest_that_is_not_compiled():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("AndroidManifest.xml", '<manifest package="com.placedesk.calls"/>')
    with pytest.raises(mobile_app.NotTheApp, match="compiled"):
        mobile_app.read_apk(out.getvalue())


# --------------------------------------------------------------------------- #
#  Over HTTP
# --------------------------------------------------------------------------- #
class MemoryStorage:
    def __init__(self):
        self.files: dict[str, bytes] = {}

    def save(self, key, data, content_type=None):
        self.files[key] = data
        return key

    def load(self, key):
        return self.files[key]


class FakeQr:
    def __init__(self, payload):
        self.payload = payload

    def svg_data_uri(self, **_kwargs):
        return f"data:image/svg+xml,qr-of:{self.payload}"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(security, "_ITERATIONS", 1_000)
    client = mongomock.MongoClient(tz_aware=True)
    db = client["mobile"]
    repo = UserRepository(collection=client["users"]["users"])
    people = {
        "admin": repo.create("admin@adira.test", "pw-admin", name="Asha", role="admin"),
        "ravi": repo.create("ravi@adira.test", "pw-ravi", name="Ravi", role="staff", branch="Mount Road"),
    }
    storage = MemoryStorage()
    monkeypatch.setattr(mobile_app, "_cached", ("", b""))
    monkeypatch.setattr(mobile_app, "_storage", lambda name=None: storage)
    monkeypatch.setattr(mobile_app, "_segno", lambda: SimpleNamespace(make=lambda payload, error=None: FakeQr(payload)))
    with patch("app.mobile_calls.get_db", return_value=db):
        yield {"client": TestClient(app), "db": db, "people": people, "storage": storage}
    app.dependency_overrides.clear()


def as_session(env, who):
    app.dependency_overrides[current_user] = lambda: env["people"][who].to_public()


def upload(env, data, who="admin", name="app-release.apk"):
    as_session(env, who)
    return env["client"].post("/api/mobile/app", files={"file": (name, data, "application/octet-stream")})


def test_before_any_upload_the_crm_says_so(env):
    as_session(env, "ravi")
    info = env["client"].get("/api/mobile/app/info").json()
    assert info["available"] is False
    assert info["page_url"] == "http://testserver/api/mobile/app"
    app.dependency_overrides.clear()
    assert env["client"].get("/api/mobile/app/download").status_code == 404
    page = env["client"].get("/api/mobile/app")
    assert page.status_code == 404
    assert "hasn't been put on the CRM yet" in page.text


def test_an_admin_uploads_and_a_phone_downloads_without_signing_in(env):
    data = apk(version="0.3.0", code=3)
    response = upload(env, data)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["available"] is True
    assert body["version"] == "0.3.0" and body["version_code"] == 3
    assert body["file_name"] == "PlaceDesk-Calls-0.3.0.apk"
    assert body["size"] == len(data)
    assert body["uploaded_by"] == "Asha"
    assert body["qr_svg"] == "data:image/svg+xml,qr-of:http://testserver/api/mobile/app"

    app.dependency_overrides.clear()  # the phone has no CRM session
    page = env["client"].get("/api/mobile/app")
    assert page.status_code == 200
    assert "Version 0.3.0" in page.text and 'href="app/download"' in page.text
    assert page.headers["content-security-policy"].startswith("default-src 'none'")

    download = env["client"].get("/api/mobile/app/download")
    assert download.status_code == 200
    assert download.content == data
    assert download.headers["content-type"] == "application/vnd.android.package-archive"
    assert download.headers["content-disposition"] == 'attachment; filename="PlaceDesk-Calls-0.3.0.apk"'


def test_everyone_signed_in_sees_the_qr_but_only_an_admin_uploads(env):
    assert upload(env, apk(), who="ravi").status_code == 403
    assert env["storage"].files == {}
    upload(env, apk())
    as_session(env, "ravi")
    info = env["client"].get("/api/mobile/app/info").json()
    assert info["available"] is True and info["version"] == "0.3.0"


def test_the_qr_needs_a_crm_session(env):
    assert env["client"].get("/api/mobile/app/info").status_code == 401
    assert env["client"].post("/api/mobile/app", files={"file": ("a.apk", apk())}).status_code == 401


def test_the_newest_upload_is_what_phones_get(env):
    upload(env, apk(version="0.3.0", code=3))
    newer = apk(version="0.4.0", code=4)
    assert upload(env, newer).status_code == 200
    assert env["client"].get("/api/mobile/app/download").content == newer
    # The same version again (say, rebuilt) is taken too.
    again = apk(version="0.4.0", code=4) + b""
    assert upload(env, again).status_code == 200


def test_many_downloads_read_the_file_once(env, monkeypatch):
    data = apk()
    upload(env, data)
    reads = []
    load = env["storage"].load
    monkeypatch.setattr(env["storage"], "load", lambda key: reads.append(key) or load(key))
    for _ in range(5):
        assert env["client"].get("/api/mobile/app/download").content == data
    assert len(reads) == 1
    newer = apk(version="0.4.0", code=4)
    upload(env, newer)
    assert env["client"].get("/api/mobile/app/download").content == newer
    assert len(reads) == 2


def test_an_older_version_is_refused(env):
    upload(env, apk(version="0.4.0", code=4))
    response = upload(env, apk(version="0.3.0", code=3))
    assert response.status_code == 409
    assert "older than the 0.4.0" in response.json()["detail"]
    as_session(env, "ravi")
    assert env["client"].get("/api/mobile/app/info").json()["version"] == "0.4.0"


def test_another_app_is_refused_with_the_reason(env):
    response = upload(env, apk(package="com.example.other"))
    assert response.status_code == 422
    assert "com.example.other, not PlaceDesk Calls" in response.json()["detail"]
    assert env["db"][mobile_app.RELEASES].count_documents({}) == 0


def test_a_huge_file_is_refused(env, monkeypatch):
    monkeypatch.setattr(mobile_app, "MAX_APK_BYTES", 1000)
    assert upload(env, apk() + bytes(2000)).status_code == 413


def test_the_qr_points_where_the_crm_reached_the_api(env):
    as_session(env, "ravi")
    info = env["client"].get(
        "/api/mobile/app/info", headers={"host": "api.placedesk.in", "x-forwarded-proto": "https"},
    ).json()
    assert info["page_url"] == "https://api.placedesk.in/api/mobile/app"
    info = env["client"].get("/api/mobile/app/info", headers={"host": "crm.local:8000"}).json()
    assert info["page_url"] == "http://crm.local:8000/api/mobile/app"
    info = env["client"].get(
        "/api/mobile/app/info", headers={"host": "api.placedesk.in:443", "x-forwarded-proto": "https"},
    ).json()
    assert info["page_url"] == "https://api.placedesk.in/api/mobile/app"


def test_the_qr_can_name_its_own_address_without_moving_the_phone_api(env, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "mobile_app_host", "call.adiragroups.com", raising=False)
    monkeypatch.setattr(settings, "mobile_api_host", "api.example.test", raising=False)
    as_session(env, "ravi")
    info = env["client"].get("/api/mobile/app/info", headers={"host": "backend.sslip.io"}).json()
    assert info["page_url"] == "https://call.adiragroups.com/api/mobile/app"
    assert info["qr_svg"] == "data:image/svg+xml,qr-of:https://call.adiragroups.com/api/mobile/app"
    monkeypatch.setattr(settings, "mobile_app_host", "", raising=False)
    info = env["client"].get("/api/mobile/app/info", headers={"host": "backend.sslip.io"}).json()
    assert info["page_url"] == "http://api.example.test/api/mobile/app"


@pytest.mark.parametrize("host, proto", [
    ('evil.test/"><script>', "https"),
    ("api.placedesk.in", "javascript"),
])
def test_a_strange_host_or_scheme_never_reaches_the_qr(env, host, proto):
    as_session(env, "ravi")
    info = env["client"].get("/api/mobile/app/info", headers={"host": host, "x-forwarded-proto": proto}).json()
    if info["page_url"]:
        assert info["page_url"] == "https://api.placedesk.in/api/mobile/app"
    else:
        assert info["qr_svg"] is None


# --------------------------------------------------------------------------- #
#  A Call button pressed on a computer
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("written", "dialled"),
    [
        ("+91 98765 43210", "tel:+919876543210"),  # a chat's number, with its country
        ("919876543210", "tel:+919876543210"),  # the same, stored as digits
        ("98765 43210", "tel:9876543210"),  # a candidate's number as typed: dialled as local
        ("(044) 2345-6789", "tel:04423456789"),
    ],
)
def test_a_call_from_a_computer_is_handed_to_a_phone_as_a_code_its_camera_reads(env, written, dialled):
    """A computer cannot ring anyone: what was missing for administrators, who work at one."""
    for who in ("admin", "ravi"):
        as_session(env, who)
        found = env["client"].get("/api/mobile/dial-code", params={"number": written})
        assert found.status_code == 200, found.text
        assert found.json() == {"tel": dialled, "qr_svg": f"data:image/svg+xml,qr-of:{dialled}"}


@pytest.mark.parametrize("written", ["", "call me", "12345", "+91 98765 43210 ext 5", "1" * 16, "tel:+919876543210"])
def test_only_a_phone_number_becomes_a_dial_code(env, written):
    as_session(env, "ravi")
    assert env["client"].get("/api/mobile/dial-code", params={"number": written}).status_code == 422


def test_a_dial_code_needs_a_crm_session(env):
    assert env["client"].get("/api/mobile/dial-code", params={"number": "+919876543210"}).status_code == 401
