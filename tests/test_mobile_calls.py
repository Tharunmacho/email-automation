"""Calls uploaded by the Call CRM Android app (`app.mobile_calls`)."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app, current_user  # before app.mobile_calls: it imports from routes
import app.mobile_calls as mobile
from app.core import security
from app.db.users import UserRepository

AUDIO = b"\x00\x00\x00\x18ftypM4A fake call audio bytes" * 50
AUDIO_SHA = hashlib.sha256(AUDIO).hexdigest()


class Storage:
    def __init__(self):
        self.files = {}

    def save(self, key, data, content_type=None):
        self.files[key] = (data, content_type)
        return key

    def load(self, key):
        return self.files[key][0]

    def exists(self, key):
        return key in self.files

    def delete(self, key):
        self.files.pop(key, None)


@pytest.fixture
def env(monkeypatch):
    # Real PBKDF2 hashes, just cheaper ones: login runs the production code path.
    monkeypatch.setattr(security, "_ITERATIONS", 1_000)
    client = mongomock.MongoClient(tz_aware=True)
    db = client["mobile-calls"]
    repo = UserRepository(collection=client["users"]["users"])
    people = {
        "ravi": repo.create("ravi@adira.test", "pw-ravi", name="Ravi", role="staff", branch="Mount Road"),
        "arun": repo.create("arun@adira.test", "pw-arun", name="Arun", role="staff", branch="Royapettah"),
        "meena": repo.create("meena@adira.test", "pw-meena", name="Meena", role="manager", branch="Mount Road"),
        "kumar": repo.create("kumar@adira.test", "pw-kumar", name="Kumar", role="manager", branch="Royapettah"),
        "admin": repo.create("yoosuf@adira.test", "pw-admin", name="Yoosuf", role="admin"),
    }
    storage = Storage()
    with patch("app.mobile_calls.users", repo), \
         patch("app.mobile_calls.get_db", return_value=db), \
         patch("app.mobile_calls.get_storage_backend", return_value=storage):
        yield {"client": TestClient(app), "db": db, "repo": repo, "people": people, "storage": storage}
    app.dependency_overrides.clear()


def login(env, who, device="dev-1", password=None):
    person = env["people"][who]
    response = env["client"].post("/api/mobile/login", json={
        "email": person.email, "password": password or f"pw-{who if who != 'admin' else 'admin'}",
        "device_id": device, "device_name": "Redmi Note 13", "app_version": "0.2.0",
    })
    assert response.status_code == 200, response.text
    return response.json()["token"]


def meta(client_call_id="call-1", **changes):
    body = {
        "client_call_id": client_call_id,
        "direction": "outgoing",
        "phone_number": "+91 98765 43210",
        "contact_name": "Ramesh",
        "started_at": "2026-11-25T10:15:04+05:30",
        "ended_at": "2026-11-25T10:19:41+05:30",
        "duration_sec": 277,
        "sim_slot": 0,
        "app_version": "0.2.0",
        "disposition": None,
        "notes": None,
        "has_recording": False,
        "some_future_field": "ignored",
    }
    body.update(changes)
    return body


def upload(env, token, body, audio=None, filename="call.m4a"):
    files = {"recording": (filename, audio, "audio/mp4")} if audio is not None else None
    return env["client"].post(
        "/api/mobile/calls",
        data={"metadata": json.dumps(body) if not isinstance(body, str) else body},
        files=files,
        headers={"X-Api-Key": token},
    )


def as_session(who, env):
    app.dependency_overrides[current_user] = lambda: env["people"][who].to_public()


# --------------------------------------------------------------------------- #
#  Device sign-in
# --------------------------------------------------------------------------- #
def test_login_returns_token_and_stores_only_its_hash(env):
    response = env["client"].post("/api/mobile/login", json={
        "email": "Ravi@Adira.test", "password": "pw-ravi", "device_id": "dev-1",
        "device_name": "Redmi Note 13", "app_version": "0.2.0",
    })
    assert response.status_code == 200
    body = response.json()
    assert body["device_id"] == "dev-1"
    # `phone` lets the app pick the work SIM itself; nothing else of the account leaves.
    assert set(body["user"]) == {"id", "name", "email", "role", "branch", "staff_code", "phone"}
    assert body["user"]["name"] == "Ravi" and body["user"]["branch"] == "Mount Road"

    device = env["db"][mobile.DEVICES].find_one({"device_id": "dev-1"})
    assert device["token_hash"] == hashlib.sha256(body["token"].encode()).hexdigest()
    assert body["token"] not in json.dumps({k: str(v) for k, v in device.items()})

    me = env["client"].get("/api/mobile/me", headers={"X-Api-Key": body["token"]})
    assert me.status_code == 200
    assert me.json()["user"]["id"] == env["people"]["ravi"].id
    assert me.json()["device"] == {"device_id": "dev-1", "device_name": "Redmi Note 13"}


def test_login_refuses_bad_password_inactive_and_no_crm_access(env):
    client = env["client"]
    payload = {"email": "ravi@adira.test", "password": "wrong", "device_id": "dev-1"}
    response = client.post("/api/mobile/login", json=payload)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid email or password"}

    users = env["repo"]._coll
    users.update_one({"_id": env["people"]["ravi"].id}, {"$set": {"active": False}})
    assert client.post("/api/mobile/login", json={**payload, "password": "pw-ravi"}).status_code == 401

    users.update_one({"_id": env["people"]["arun"].id}, {"$set": {"crm_access": False}})
    blocked = client.post("/api/mobile/login", json={"email": "arun@adira.test", "password": "pw-arun", "device_id": "d"})
    assert blocked.status_code == 401


def test_signing_in_again_rotates_the_token(env):
    first = login(env, "ravi")
    second = login(env, "ravi")
    assert first != second
    assert env["db"][mobile.DEVICES].count_documents({}) == 1
    assert env["client"].get("/api/mobile/me", headers={"X-Api-Key": first}).status_code == 401
    assert env["client"].get("/api/mobile/me", headers={"X-Api-Key": second}).status_code == 200


def test_another_user_on_the_same_phone_closes_the_previous_token(env):
    ravi = login(env, "ravi", device="shared")
    arun = login(env, "arun", device="shared")
    assert env["client"].get("/api/mobile/me", headers={"X-Api-Key": ravi}).status_code == 401
    assert env["client"].get("/api/mobile/me", headers={"X-Api-Key": arun}).status_code == 200


def test_device_endpoints_need_a_live_token(env):
    client = env["client"]
    for headers in ({}, {"X-Api-Key": ""}, {"X-Api-Key": "not-a-token"}):
        response = client.get("/api/mobile/config", headers=headers)
        assert response.status_code == 401
        assert response.json() == {"detail": "Device not signed in"}
    assert upload(env, "not-a-token", meta()).status_code == 401


def test_logout_and_deactivation_end_the_device_session(env):
    token = login(env, "ravi")
    assert env["client"].post("/api/mobile/logout", headers={"X-Api-Key": token}).json() == {"status": "signed_out"}
    assert env["client"].get("/api/mobile/me", headers={"X-Api-Key": token}).status_code == 401

    token = login(env, "ravi")
    env["repo"]._coll.update_one({"_id": env["people"]["ravi"].id}, {"$set": {"active": False}})
    assert env["client"].get("/api/mobile/me", headers={"X-Api-Key": token}).status_code == 401


def test_config_lists_dispositions(env):
    token = login(env, "ravi")
    body = env["client"].get("/api/mobile/config", headers={"X-Api-Key": token}).json()
    assert body == {
        "dispositions": ["interested", "callback", "not_interested", "not_reachable", "wrong_number", "dnd"],
        "max_recording_mb": 80,
    }


# --------------------------------------------------------------------------- #
#  Upload
# --------------------------------------------------------------------------- #
def test_upload_with_recording_is_stored_and_verified(env):
    token = login(env, "ravi")
    response = upload(env, token, meta(has_recording=True, recording_format="m4a", recording_source="phone",
                                       recording_sha256=AUDIO_SHA.upper(), recording_bytes=len(AUDIO)), AUDIO)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "stored"

    doc = env["db"][mobile.CALLS].find_one({"_id": body["server_call_id"]})
    assert doc["client_call_id"] == "call-1"
    assert doc["user_id"] == env["people"]["ravi"].id and doc["user_name"] == "Ravi"
    assert doc["branch"] == "Mount Road" and doc["device_id"] == "dev-1"
    assert doc["phone_normalized"] == "9876543210"
    assert doc["started_at"] == datetime(2026, 11, 25, 4, 45, 4, tzinfo=timezone.utc)
    assert doc["duration_sec"] == 277 and doc["direction"] == "outgoing"
    assert "some_future_field" not in doc
    key = f"mobile_calls/{body['server_call_id']}/recording.m4a"
    assert doc["recording"] == {
        "key": key, "content_type": "audio/mp4", "size": len(AUDIO), "sha256": AUDIO_SHA,
        "format": "m4a", "source": "phone",
    }
    assert env["storage"].files[key] == (AUDIO, "audio/mp4")


def test_recording_format_falls_back_to_the_filename(env):
    token = login(env, "ravi")
    response = upload(env, token, meta(), AUDIO, filename="Call_9876543210.amr")
    assert response.status_code == 201
    doc = env["db"][mobile.CALLS].find_one({"_id": response.json()["server_call_id"]})
    assert doc["recording"]["format"] == "amr" and doc["recording"]["content_type"] == "audio/amr"


def test_naive_timestamps_are_read_as_indian_time(env):
    token = login(env, "ravi")
    response = upload(env, token, meta(started_at="2026-11-25T10:15:04", ended_at=None))
    doc = env["db"][mobile.CALLS].find_one({"_id": response.json()["server_call_id"]})
    assert doc["started_at"] == datetime(2026, 11, 25, 4, 45, 4, tzinfo=timezone.utc)
    assert doc["ended_at"] is None


def test_a_missed_or_declined_call_is_stored_with_no_talk_time_however_long_it_rang(env):
    """Some phones send how long a missed call rang as its duration: that is not talk."""
    token = login(env, "ravi")
    for call_id, direction, duration in [
        ("rang-out", "missed", 14), ("turned-down", "rejected", 6), ("missed-plain", "missed", 0),
        ("answered", "incoming", 75), ("dialled", "outgoing", 31), ("nobody-home", "outgoing", 0),
    ]:
        assert upload(env, token, meta(call_id, direction=direction, duration_sec=duration)).status_code == 201
    stored = {
        doc["client_call_id"]: (doc["duration_sec"], doc["ring_sec"])
        for doc in env["db"][mobile.CALLS].find()
    }
    assert stored == {
        "rang-out": (0, 14), "turned-down": (0, 6), "missed-plain": (0, None),
        # A call that connected keeps its talk time, whichever way it went.
        "answered": (75, None), "dialled": (31, None), "nobody-home": (0, None),
    }


def test_repeat_upload_is_409_and_late_recording_is_attached(env):
    token = login(env, "ravi")
    first = upload(env, token, meta())
    assert first.status_code == 201
    server_call_id = first.json()["server_call_id"]
    assert env["db"][mobile.CALLS].find_one({"_id": server_call_id})["recording"] is None

    again = upload(env, token, meta())
    assert again.status_code == 409
    assert again.json() == {"server_call_id": server_call_id, "status": "duplicate"}

    late = upload(env, token, meta(recording_source="mic"), AUDIO)
    assert late.status_code == 200
    assert late.json() == {"server_call_id": server_call_id, "status": "recording_attached"}
    doc = env["db"][mobile.CALLS].find_one({"_id": server_call_id})
    assert doc["recording"]["size"] == len(AUDIO) and doc["recording"]["source"] == "mic"

    third = upload(env, token, meta(), AUDIO)
    assert third.status_code == 409
    assert third.json()["server_call_id"] == server_call_id
    assert env["db"][mobile.CALLS].count_documents({}) == 1
    assert len(env["storage"].files) == 1


def test_same_call_id_from_another_user_is_not_touched(env):
    ravi = login(env, "ravi")
    arun = login(env, "arun", device="dev-2")
    server_call_id = upload(env, ravi, meta()).json()["server_call_id"]
    response = upload(env, arun, meta(), AUDIO)
    assert response.status_code == 409
    doc = env["db"][mobile.CALLS].find_one({"_id": server_call_id})
    assert doc["user_id"] == env["people"]["ravi"].id and doc["recording"] is None
    assert env["storage"].files == {}


def test_checksum_mismatch_is_refused_and_nothing_is_stored(env):
    token = login(env, "ravi")
    response = upload(env, token, meta(recording_sha256="0" * 64), AUDIO)
    assert response.status_code == 422
    assert response.json() == {"detail": "recording checksum mismatch"}
    assert env["db"][mobile.CALLS].count_documents({}) == 0
    assert env["storage"].files == {}


def test_oversized_recording_is_413(env, monkeypatch):
    monkeypatch.setattr(mobile, "MAX_RECORDING_BYTES", 10)
    token = login(env, "ravi")
    response = upload(env, token, meta(), AUDIO)
    assert response.status_code == 413
    assert env["db"][mobile.CALLS].count_documents({}) == 0


@pytest.mark.parametrize("bad", [
    "{not json",
    "[1, 2]",
    json.dumps({k: v for k, v in meta().items() if k != "started_at"}),
    json.dumps({k: v for k, v in meta().items() if k != "client_call_id"}),
    json.dumps(meta(direction="sideways")),
    json.dumps(meta(duration_sec=-5)),
    json.dumps(meta(client_call_id="x" * 65)),
    json.dumps(meta(recording_sha256="abc")),
])
def test_bad_metadata_is_422(env, bad):
    token = login(env, "ravi")
    response = upload(env, token, bad)
    assert response.status_code == 422, response.text
    assert env["db"][mobile.CALLS].count_documents({}) == 0


def test_missing_metadata_is_422(env):
    token = login(env, "ravi")
    response = env["client"].post("/api/mobile/calls", data={}, headers={"X-Api-Key": token})
    assert response.status_code == 422


# --------------------------------------------------------------------------- #
#  Disposition
# --------------------------------------------------------------------------- #
def test_patch_updates_own_call_only(env):
    ravi = login(env, "ravi")
    arun = login(env, "arun", device="dev-2")
    upload(env, ravi, meta())
    response = env["client"].patch("/api/mobile/calls/call-1", headers={"X-Api-Key": ravi}, json={
        "disposition": "interested", "notes": "call back Friday", "follow_up_at": "2026-11-28T11:00:00+05:30",
    })
    assert response.status_code == 200 and response.json() == {"status": "updated"}
    doc = env["db"][mobile.CALLS].find_one({"client_call_id": "call-1"})
    assert doc["disposition"] == "interested" and doc["notes"] == "call back Friday"
    assert doc["follow_up_at"] == datetime(2026, 11, 28, 5, 30, tzinfo=timezone.utc)

    # Only the fields sent change.
    env["client"].patch("/api/mobile/calls/call-1", headers={"X-Api-Key": ravi}, json={"notes": "moved"})
    doc = env["db"][mobile.CALLS].find_one({"client_call_id": "call-1"})
    assert doc["disposition"] == "interested" and doc["notes"] == "moved"

    other = env["client"].patch("/api/mobile/calls/call-1", headers={"X-Api-Key": arun}, json={"disposition": "dnd"})
    assert other.status_code == 404
    missing = env["client"].patch("/api/mobile/calls/nope", headers={"X-Api-Key": ravi}, json={"disposition": "dnd"})
    assert missing.status_code == 404
    assert env["db"][mobile.CALLS].find_one({"client_call_id": "call-1"})["disposition"] == "interested"


# --------------------------------------------------------------------------- #
#  CRM staff views
# --------------------------------------------------------------------------- #
def _seed_calls(env):
    ravi = login(env, "ravi")
    arun = login(env, "arun", device="dev-2")
    upload(env, ravi, meta("r-1"), AUDIO)
    upload(env, ravi, meta("r-2", phone_number="044 2222 3333", direction="incoming",
                           started_at="2026-11-26T09:00:00+05:30"))
    upload(env, arun, meta("a-1", started_at="2026-11-24T18:00:00+05:30"), AUDIO)


def _ids(response):
    assert response.status_code == 200, response.text
    return [row["client_call_id"] for row in response.json()["items"]]


def test_listing_follows_payroll_visibility(env):
    _seed_calls(env)
    client = env["client"]

    as_session("ravi", env)
    assert _ids(client.get("/api/mobile/calls")) == ["r-2", "r-1"]
    assert _ids(client.get("/api/mobile/calls", params={"user_id": env["people"]["arun"].id})) == []

    as_session("admin", env)
    assert _ids(client.get("/api/mobile/calls")) == ["r-2", "r-1", "a-1"]

    as_session("meena", env)  # Mount Road manager: Ravi, not Arun
    assert _ids(client.get("/api/mobile/calls")) == ["r-2", "r-1"]

    as_session("kumar", env)  # Royapettah manager: Arun only
    assert _ids(client.get("/api/mobile/calls")) == ["a-1"]


def test_listing_filters(env):
    _seed_calls(env)
    client = env["client"]
    as_session("admin", env)
    assert _ids(client.get("/api/mobile/calls", params={"phone": "9876543210"})) == ["r-1", "a-1"]
    assert _ids(client.get("/api/mobile/calls", params={"phone": "12"})) == []
    assert _ids(client.get("/api/mobile/calls", params={"direction": "incoming"})) == ["r-2"]
    assert _ids(client.get("/api/mobile/calls", params={"date_from": "2026-11-25", "date_to": "2026-11-25"})) == ["r-1"]
    assert _ids(client.get("/api/mobile/calls", params={"date_from": "2026-11-25"})) == ["r-2", "r-1"]
    assert _ids(client.get("/api/mobile/calls", params={"limit": 1})) == ["r-2"]
    assert client.get("/api/mobile/calls", params={"limit": 501}).status_code == 422

    row = client.get("/api/mobile/calls", params={"direction": "outgoing", "limit": 1}).json()["items"][0]
    assert row["has_recording"] is True and "key" not in row["recording"]
    assert row["started_at"] == "2026-11-25T04:45:04+00:00"


def test_recording_download_respects_visibility(env):
    _seed_calls(env)
    client = env["client"]
    as_session("admin", env)
    rows = {row["client_call_id"]: row for row in client.get("/api/mobile/calls").json()["items"]}

    as_session("ravi", env)
    response = client.get(f"/api/mobile/calls/{rows['r-1']['id']}/recording")
    assert response.status_code == 200
    assert response.content == AUDIO
    assert response.headers["content-type"] == "audio/mp4"
    assert client.get(f"/api/mobile/calls/{rows['a-1']['id']}/recording").status_code == 404
    assert client.get(f"/api/mobile/calls/{rows['r-2']['id']}/recording").status_code == 404  # no audio

    as_session("admin", env)
    assert client.get(f"/api/mobile/calls/{rows['a-1']['id']}/recording").status_code == 200


def test_devices_hide_the_token_hash_and_can_be_revoked(env):
    ravi = login(env, "ravi")
    arun = login(env, "arun", device="dev-2")
    client = env["client"]

    as_session("ravi", env)
    items = client.get("/api/mobile/devices").json()["items"]
    assert [item["device_id"] for item in items] == ["dev-1"]
    assert "token_hash" not in items[0] and items[0]["revoked"] is False
    arun_doc = env["db"][mobile.DEVICES].find_one({"device_id": "dev-2"})
    assert client.delete(f"/api/mobile/devices/{arun_doc['_id']}").status_code == 404

    as_session("admin", env)
    items = client.get("/api/mobile/devices").json()["items"]
    assert sorted(item["device_id"] for item in items) == ["dev-1", "dev-2"]
    assert all("token_hash" not in item for item in items)
    assert client.delete(f"/api/mobile/devices/{arun_doc['_id']}").json() == {"status": "revoked"}
    assert client.get("/api/mobile/me", headers={"X-Api-Key": arun}).status_code == 401
    assert client.get("/api/mobile/me", headers={"X-Api-Key": ravi}).status_code == 200


def test_calls_stored_with_a_ring_time_as_talk_time_are_set_right_at_start_up():
    db = mongomock.MongoClient(tz_aware=True)["repair"]
    old = [
        ("rang-out", "missed", 12), ("turned-down", "rejected", 5), ("missed-plain", "missed", 0),
        ("answered", "incoming", 40), ("dialled", "outgoing", 30),
    ]
    db[mobile.CALLS].insert_many([
        {"_id": call_id, "client_call_id": call_id, "direction": direction, "duration_sec": duration}
        for call_id, direction, duration in old
    ])
    with patch("app.mobile_calls.get_db", return_value=db):
        mobile.ensure_mobile_call_indexes()
        mobile.ensure_mobile_call_indexes()  # Every start runs it: the second finds nothing to do.
    after = {doc["_id"]: (doc["duration_sec"], doc.get("ring_sec")) for doc in db[mobile.CALLS].find()}
    assert after == {
        "rang-out": (0, 12), "turned-down": (0, 5), "missed-plain": (0, None),
        "answered": (40, None), "dialled": (30, None),
    }


def test_a_repair_that_fails_does_not_stop_the_start_up():
    db = mongomock.MongoClient(tz_aware=True)["repair-fails"]
    with patch("app.mobile_calls.get_db", return_value=db), \
         patch("app.mobile_calls._repair_ring_times", side_effect=RuntimeError("database busy")):
        mobile.ensure_mobile_call_indexes()
    assert "mobile_call_client_id" in db[mobile.CALLS].index_information()


def test_indexes_make_client_call_id_unique():
    db = mongomock.MongoClient(tz_aware=True)["indexes"]
    with patch("app.mobile_calls.get_db", return_value=db):
        mobile.ensure_mobile_call_indexes()
    db[mobile.CALLS].insert_one({"_id": "a", "client_call_id": "same"})
    with pytest.raises(Exception):
        db[mobile.CALLS].insert_one({"_id": "b", "client_call_id": "same"})
