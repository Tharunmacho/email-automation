"""QR pairing (`app.mobile_pairing`) and the phone's candidates and tasks (`app.mobile_desk`)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app, current_user  # before the mobile modules: they import from routes
import app.mobile_pairing as pairing
from app.core import security
from app.db.users import UserRepository


class FakeQr:
    def svg_data_uri(self, **_kwargs):
        return "data:image/svg+xml,fake"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(security, "_ITERATIONS", 1_000)
    client = mongomock.MongoClient(tz_aware=True)
    db = client["mobile"]
    repo = UserRepository(collection=client["users"]["users"])
    people = {
        "ravi": repo.create("ravi@adira.test", "pw-ravi", name="Ravi", role="staff", branch="Mount Road"),
        "kumar": repo.create("kumar@adira.test", "pw-kumar", name="Kumar", role="manager", branch="Royapettah"),
    }
    # segno is optional on the server; these tests stand in for it.
    monkeypatch.setattr(pairing, "_segno", lambda: SimpleNamespace(make=lambda payload, error=None: FakeQr()))
    with patch("app.mobile_calls.users", repo), \
         patch("app.mobile_calls.get_db", return_value=db), \
         patch("app.mobile_desk._candidates", return_value=db["candidates"]), \
         patch("app.api.routes.repo", return_value=SimpleNamespace(_coll=db["candidates"])):
        yield {"client": TestClient(app), "db": db, "repo": repo, "people": people}
    app.dependency_overrides.clear()


def as_session(env, who):
    app.dependency_overrides[current_user] = lambda: env["people"][who].to_public()


def new_qr(env, who="ravi") -> dict:
    as_session(env, who)
    response = env["client"].post("/api/mobile/pairing")
    assert response.status_code == 200, response.text
    return response.json()


def claim(env, payload, device="dev-1"):
    return env["client"].post("/api/mobile/pairing/claim", json={
        "code": payload, "device_id": device, "device_name": "Nokia G21", "app_version": "0.1.0",
    })


# --------------------------------------------------------------------------- #
#  QR pairing
# --------------------------------------------------------------------------- #
def test_qr_holds_a_one_time_code_stored_only_as_a_hash(env):
    qr = new_qr(env)
    assert qr["qr_payload"].startswith("placedesk-pair:")
    assert qr["qr_svg"].startswith("data:image/svg+xml")
    assert qr["ttl_seconds"] == 120
    code = qr["qr_payload"].removeprefix("placedesk-pair:").split("@")[0]
    stored = env["db"]["mobile_pairings"].find_one({"_id": qr["pairing_id"]})
    assert code not in str(stored)
    assert stored["user_id"] == env["people"]["ravi"].id


def test_qr_names_the_server_the_crm_reached_this_api_on(env):
    # One phone app serves every CRM and goes where the QR says.
    assert new_qr(env)["qr_payload"].endswith("@testserver")


def test_a_configured_server_wins(env, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "mobile_api_host", "Api.Example.com:443")
    assert new_qr(env)["qr_payload"].endswith("@api.example.com")


def test_a_host_that_is_not_a_plain_name_is_left_out(env, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "mobile_api_host", "evil.example/path")
    assert "@" not in new_qr(env)["qr_payload"]


def test_the_code_alone_still_signs_in(env):
    # An older app, or a QR with no server in it.
    qr = new_qr(env)
    assert claim(env, qr["qr_payload"].split("@")[0]).status_code == 200


def test_scanning_signs_the_phone_in_as_that_user(env):
    qr = new_qr(env, "kumar")
    app.dependency_overrides.clear()  # the phone has no CRM session
    response = claim(env, qr["qr_payload"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["email"] == "kumar@adira.test"
    me = env["client"].get("/api/mobile/me", headers={"X-Api-Key": body["token"]})
    assert me.status_code == 200
    assert me.json()["user"]["name"] == "Kumar"


def test_a_code_works_once(env):
    qr = new_qr(env)
    assert claim(env, qr["qr_payload"]).status_code == 200
    second = claim(env, qr["qr_payload"], device="dev-2")
    assert second.status_code == 410
    assert "expired or was already used" in second.json()["detail"]


def test_an_expired_code_is_refused(env):
    qr = new_qr(env)
    env["db"]["mobile_pairings"].update_one(
        {"_id": qr["pairing_id"]}, {"$set": {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}}
    )
    assert claim(env, qr["qr_payload"]).status_code == 410


def test_unknown_code_is_refused(env):
    assert claim(env, "placedesk-pair:not-a-real-code").status_code == 410


def test_a_new_qr_retires_the_old_one(env):
    old = new_qr(env)
    new = new_qr(env)
    assert claim(env, old["qr_payload"]).status_code == 410
    assert claim(env, new["qr_payload"]).status_code == 200


def test_crm_page_sees_the_phone_link(env):
    qr = new_qr(env)
    status = env["client"].get(f"/api/mobile/pairing/{qr['pairing_id']}")
    assert status.json()["status"] == "pending"
    claim(env, qr["qr_payload"])
    status = env["client"].get(f"/api/mobile/pairing/{qr['pairing_id']}")
    assert status.json() | {"linked_at": None} == {"status": "linked", "device_name": "Nokia G21", "linked_at": None}


def test_someone_else_cannot_watch_your_pairing(env):
    qr = new_qr(env, "ravi")
    as_session(env, "kumar")
    assert env["client"].get(f"/api/mobile/pairing/{qr['pairing_id']}").status_code == 404


def test_a_switched_off_account_cannot_pair(env):
    qr = new_qr(env)
    env["repo"]._coll.update_one({"_id": env["people"]["ravi"].id}, {"$set": {"active": False}})
    assert claim(env, qr["qr_payload"]).status_code == 401


def test_qr_needs_a_crm_session(env):
    assert env["client"].post("/api/mobile/pairing").status_code == 401


def test_without_segno_the_crm_says_what_to_install(env, monkeypatch):
    monkeypatch.setattr(pairing, "_segno", lambda: None)
    as_session(env, "ravi")
    response = env["client"].post("/api/mobile/pairing")
    assert response.status_code == 503
    assert "segno" in response.json()["detail"]


# --------------------------------------------------------------------------- #
#  The phone's candidates and tasks
# --------------------------------------------------------------------------- #
def device_token(env, who):
    return claim(env, new_qr(env, who)["qr_payload"], device=f"dev-{who}").json()["token"]


def seed_candidates(env):
    now = datetime.now(timezone.utc)
    ravi, kumar = env["people"]["ravi"].id, env["people"]["kumar"].id
    env["db"]["candidates"].insert_many([
        {"_id": "c1", "candidate_code": "ADR-001", "assigned_staff_id": kumar, "assigned_staff_name": "Kumar", "profile": {"full_name": "Priya N", "phone": "+91 90000 11111", "job_title": "Welder"},
         "phone_key": "9000011111", "evaluation_status": "shortlisted", "recruitment_status": "interviewing", "updated_at": now},
        {"_id": "c2", "candidate_code": "ADR-002", "assigned_staff_id": kumar, "profile": {"full_name": "Arjun K", "phone": "9000022222"},
         "evaluation_status": "callback", "evaluated_at": now - timedelta(hours=30), "evaluation_notes": "Call after 5pm", "updated_at": now - timedelta(days=1)},
        {"_id": "c3", "assigned_staff_id": ravi, "assigned_staff_name": "Ravi", "profile": {"full_name": "Ravi's lead", "phone": "9000033333"},
         "evaluation_status": "callback", "evaluated_at": now, "updated_at": now - timedelta(hours=1)},
        # Written by the WhatsApp bot: the number lives at the top level.
        {"_id": "c4", "assigned_staff_id": kumar, "waId": "919000044444", "profile": {"full_name": "Bot lead"}, "updated_at": now - timedelta(days=2)},
    ])


def test_staff_phone_lists_only_their_candidates(env):
    seed_candidates(env)
    token = device_token(env, "ravi")
    app.dependency_overrides.clear()
    body = env["client"].get("/api/mobile/candidates", headers={"X-Api-Key": token}).json()
    assert [c["id"] for c in body["items"]] == ["c3"]
    assert body["scope"] == "own"


def test_manager_phone_lists_the_whole_desk_like_the_crm(env):
    seed_candidates(env)
    token = device_token(env, "kumar")
    app.dependency_overrides.clear()
    body = env["client"].get("/api/mobile/candidates", headers={"X-Api-Key": token}).json()
    items = body["items"]
    assert body["scope"] == "all"
    assert [c["id"] for c in items] == ["c1", "c3", "c2", "c4"]
    first = items[0]
    assert first["name"] == "Priya N" and first["code"] == "ADR-001" and first["job_title"] == "Welder"
    assert first["evaluation_status"] == "shortlisted" and first["recruitment_status"] == "interviewing"
    assert first["assigned_staff_name"] == "Kumar" and items[1]["assigned_staff_name"] == "Ravi"
    assert items[2]["phone_key"] == "9000022222", "worked out when the profile has no phone_key"
    assert items[3]["phone"] == "919000044444" and items[3]["phone_key"] == "9000044444"


def test_staff_phone_lists_only_their_callbacks(env):
    seed_candidates(env)
    token = device_token(env, "ravi")
    body = env["client"].get("/api/mobile/tasks", headers={"X-Api-Key": token}).json()
    assert [t["candidate_id"] for t in body["items"]] == ["c3"]
    assert body["scope"] == "own"


def test_manager_phone_lists_every_callback_with_its_recruiter(env):
    seed_candidates(env)
    token = device_token(env, "kumar")
    body = env["client"].get("/api/mobile/tasks", headers={"X-Api-Key": token}).json()
    assert body["scope"] == "all"
    assert [t["candidate_id"] for t in body["items"]] == ["c2", "c3"]
    task = body["items"][0]
    assert task["state"] == "due" and task["remarks"] == "Call after 5pm" and task["phone_key"] == "9000022222"
    assert task["due_at"] and task["overdue_at"]
    assert body["items"][1]["state"] == "scheduled"
    assert body["due_after_hours"] == 24 and body["overdue_after_hours"] == 48


def test_candidates_and_tasks_need_a_device_token(env):
    assert env["client"].get("/api/mobile/candidates").status_code == 401
    assert env["client"].get("/api/mobile/tasks").status_code == 401
