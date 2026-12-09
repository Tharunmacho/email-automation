"""The team view on a manager's phone (`app.mobile_team`): `/api/mobile/team` and `/team/{user_id}`.

The clock is fixed at Friday 4 December 2026, 1 pm in Chennai, so the chart
slots can be checked exactly against the phone's own (`CallStats.buckets`).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app  # before the mobile modules: they import from routes
import app.mobile_calls as mobile
import app.mobile_team as team
from app.core import security
from app.db.users import UserRepository

IST = mobile.LOCAL_ZONE
NOW = datetime(2026, 12, 4, 13, 0, tzinfo=IST).astimezone(timezone.utc)


def ist(hour: int, minute: int = 0, days_ago: int = 0) -> datetime:
    return (datetime(2026, 12, 4, hour, minute, tzinfo=IST) - timedelta(days=days_ago)).astimezone(timezone.utc)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(security, "_ITERATIONS", 1_000)
    monkeypatch.setattr(mobile, "_now", lambda: NOW)
    client = mongomock.MongoClient(tz_aware=True)
    db = client["mobile"]
    users = UserRepository(collection=client["users"]["users"])
    people = {
        "admin": users.create("admin@adira.test", "pw", name="Admin", role="admin"),
        "kumar": users.create("kumar@adira.test", "pw", name="Kumar", role="manager", branch="Royapettah"),
        "rafi": users.create("rafi@adira.test", "pw", name="Rafi", role="manager", branch="Mount Road"),
        "asha": users.create("asha@adira.test", "pw", name="Asha", role="staff", branch="Royapettah", phone="+91 98400 11234"),
        "meena": users.create("meena@adira.test", "pw", name="Meena", role="staff", branch="Royapettah"),
        "ravi": users.create("ravi@adira.test", "pw", name="Ravi", role="staff", branch="Mount Road"),
        "gone": users.create("gone@adira.test", "pw", name="Gone", role="staff", branch="Royapettah"),
    }
    users._coll.update_one({"_id": people["gone"].id}, {"$set": {"active": False}})
    with patch("app.mobile_calls.users", users), \
         patch("app.mobile_calls.get_db", return_value=db), \
         patch("app.mobile_desk._candidates", return_value=db["candidates"]), \
         patch("app.api.routes.repo", return_value=SimpleNamespace(_coll=db["candidates"])):
        yield {"client": TestClient(app), "db": db, "people": people}


def token(env, who: str) -> str:
    return mobile.issue_device_token(env["people"][who], f"dev-{who}", "Phone", "0.3.0")["token"]


def get(env, who: str, path: str):
    return env["client"].get(f"/api/mobile{path}", headers={"X-Api-Key": token(env, who)})


def call(env, who, direction, number, started_at, duration=0, **extra):
    digits = "".join(ch for ch in number if ch.isdigit())
    env["db"][mobile.CALLS].insert_one({
        "_id": f"{who}-{started_at.isoformat()}",
        "client_call_id": f"{who}-{started_at.isoformat()}",
        "user_id": env["people"][who].id,
        "direction": direction,
        "phone_number": number,
        "phone_normalized": digits[-10:] if len(digits) >= 7 else None,
        "started_at": started_at,
        "duration_sec": duration,
        "disposition": extra.get("disposition"),
        "recording": extra.get("recording"),
    })


def seed(env):
    """Asha's Friday, a call back from Kumar, and one from Ravi in the other branch."""
    call(env, "asha", "missed", "+919000033333", ist(8, 30))
    call(env, "asha", "missed", "+919000077777", ist(9, 0))
    call(env, "asha", "outgoing", "+919000011111", ist(9, 15), 120, disposition="interested",
         recording={"key": "rec/1.m4a", "content_type": "audio/mp4", "size": 48_000})
    call(env, "asha", "outgoing", "+919000022222", ist(10, 30), 0)
    call(env, "asha", "missed", "+919000033333", ist(11, 0))
    call(env, "asha", "incoming", "+919000044444", ist(11, 30), 60)
    call(env, "asha", "rejected", "+919000055555", ist(12, 10))
    call(env, "asha", "missed", "+919000066666", ist(12, 20))
    call(env, "asha", "missed", "", ist(12, 40))  # withheld: nobody can return it
    call(env, "kumar", "outgoing", "+919000066666", ist(12, 50), 45)  # returns 12:20, half an hour on
    call(env, "ravi", "outgoing", "+919000077777", ist(9, 30), 20)  # returns 9:00, but Kumar can't see Ravi
    call(env, "asha", "outgoing", "+919000088888", ist(18, 0, days_ago=1), 30)  # Thursday
    call(env, "asha", "outgoing", "+919000022222", ist(10, 0, days_ago=10), 0)  # Tuesday 24 Nov
    call(env, "asha", "outgoing", "+919000022222", ist(10, 0, days_ago=30), 0)  # before the month
    call(env, "asha", "outgoing", "+919000011111", ist(13, 30), 10)  # after "now": a phone clock ahead
    env["db"]["candidates"].insert_many([
        {"_id": "priya", "profile": {"full_name": "Priya N"}, "phone_key": "9000011111", "updated_at": NOW,
         "assigned_staff_id": env["people"]["asha"].id},
        {"_id": "arjun", "profile": {"full_name": "Arjun K"}, "phone_key": "9000033333", "updated_at": NOW},
    ])


def row(body: dict, name: str) -> dict:
    return next(person for person in body["staff"] if person["name"] == name)


# --------------------------------------------------------------------------- #
#  Who
# --------------------------------------------------------------------------- #
def test_a_recruiters_phone_is_refused_the_team_view(env):
    assert get(env, "asha", "/team").status_code == 403
    assert get(env, "asha", f"/team/{env['people']['asha'].id}").status_code == 403


def test_a_manager_sees_their_branch_and_themselves_quiet_ones_included(env):
    body = get(env, "kumar", "/team").json()
    assert body["period"] == "today"
    assert [person["name"] for person in body["staff"]] == ["Asha", "Kumar", "Meena"]
    meena = row(body, "Meena")
    assert meena["calls"] == 0 and meena["buckets"] == [
        {"label": label, "total": 0, "connected": 0} for label in ("8", "10", "12", "2", "4", "6")
    ]
    assert meena["last_call_at"] is None and meena["avg_callback_min"] is None


def test_an_administrator_sees_every_active_employee(env):
    names = [person["name"] for person in get(env, "admin", "/team").json()["staff"]]
    assert names == ["Admin", "Asha", "Kumar", "Meena", "Rafi", "Ravi"]


def test_someone_off_the_team_is_404(env):
    assert get(env, "kumar", f"/team/{env['people']['ravi'].id}").status_code == 404
    assert get(env, "kumar", f"/team/{env['people']['rafi'].id}").status_code == 404, "another manager"
    assert get(env, "kumar", f"/team/{env['people']['gone'].id}").status_code == 404, "switched off"
    assert get(env, "rafi", f"/team/{env['people']['ravi'].id}").status_code == 200


def test_the_period_is_checked(env):
    assert get(env, "kumar", "/team?period=year").status_code == 422


# --------------------------------------------------------------------------- #
#  The numbers
# --------------------------------------------------------------------------- #
def test_todays_numbers(env):
    seed(env)
    asha = row(get(env, "kumar", "/team?period=today").json(), "Asha")
    assert asha["user_id"] == env["people"]["asha"].id
    assert asha["phone_masked"] == "+91 •••••• 1234"
    assert {key: asha[key] for key in (
        "calls", "connected", "talk_sec", "outgoing", "incoming", "missed", "declined", "not_answered",
        "missed_open", "missed_returned", "avg_callback_min", "outcomes_logged", "outcomes_expected", "outcomes",
        "recordings_uploaded",
    )} == {
        "calls": 9, "connected": 2, "talk_sec": 180, "outgoing": 2, "incoming": 1, "missed": 5, "declined": 1,
        "not_answered": 1,
        # Both calls from ...3333 and the one from ...7777 (Ravi called back, but Kumar can't see Ravi).
        "missed_open": 3, "missed_returned": 1, "avg_callback_min": 30,
        # Her one call with a candidate of hers has an outcome.
        "outcomes_logged": 1, "outcomes_expected": 1, "outcomes": {"interested": 1},
        "recordings_uploaded": 1,
    }
    assert asha["last_call_at"] == "2026-12-04T07:10:00Z"
    assert asha["buckets"] == [
        {"label": "8", "total": 3, "connected": 1},
        {"label": "10", "total": 3, "connected": 1},
        {"label": "12", "total": 3, "connected": 0},
        {"label": "2", "total": 0, "connected": 0},
        {"label": "4", "total": 0, "connected": 0},
        {"label": "6", "total": 0, "connected": 0},
    ]


def test_a_call_back_by_anyone_the_viewer_can_see_returns_a_missed_call(env):
    seed(env)
    asha = row(get(env, "admin", "/team").json(), "Asha")
    assert asha["missed_open"] == 2 and asha["missed_returned"] == 2 and asha["avg_callback_min"] == 30


def test_week_and_month_slots_match_the_phone(env):
    seed(env)
    week = row(get(env, "kumar", "/team?period=week").json(), "Asha")
    assert week["calls"] == 10
    assert [bucket["label"] for bucket in week["buckets"]] == ["Sat", "Sun", "Mon", "Tue", "Wed", "Thu", "Fri"]
    assert [(bucket["total"], bucket["connected"]) for bucket in week["buckets"]][-2:] == [(1, 1), (9, 2)]

    month = row(get(env, "kumar", "/team?period=month").json(), "Asha")
    assert month["calls"] == 11
    assert [(bucket["label"], bucket["total"], bucket["connected"]) for bucket in month["buckets"]] == [
        ("W1", 0, 0), ("W2", 0, 0), ("W3", 1, 0), ("W4", 10, 3),
    ]


def test_phone_link_state(env):
    token(env, "asha")
    env["db"][mobile.DEVICES].update_one(
        {"user_id": env["people"]["asha"].id}, {"$set": {"last_seen_at": datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)}}
    )
    token(env, "ravi")
    env["db"][mobile.DEVICES].update_one({"user_id": env["people"]["ravi"].id}, {"$set": {"revoked": True}})
    body = get(env, "admin", "/team").json()
    assert (row(body, "Asha")["device_status"], row(body, "Asha")["device_last_seen_at"]) == ("approved", "2026-12-04T06:00:00Z")
    assert row(body, "Ravi")["device_status"] == "revoked"
    assert (row(body, "Meena")["device_status"], row(body, "Meena")["device_last_seen_at"]) == ("unlinked", None)
    assert row(body, "Admin")["device_last_seen_at"] == "2026-12-04T07:30:00Z", "the asking phone was just seen"


def test_overdue_callbacks_are_counted_per_recruiter(env):
    real_now = datetime.now(timezone.utc)
    asha = env["people"]["asha"].id
    env["db"]["candidates"].insert_many([
        {"_id": "old", "assigned_staff_id": asha, "profile": {}, "evaluation_status": "callback", "evaluated_at": real_now - timedelta(hours=72)},
        {"_id": "new", "assigned_staff_id": asha, "profile": {}, "evaluation_status": "callback", "evaluated_at": real_now - timedelta(hours=1)},
        {"_id": "set", "assigned_staff_id": asha, "profile": {}, "evaluation_status": "interviewing", "callback_at": real_now - timedelta(hours=30)},
    ])
    body = get(env, "kumar", "/team").json()
    assert row(body, "Asha")["callbacks_overdue"] == 2
    assert row(body, "Kumar")["callbacks_overdue"] == 0


def test_outcomes_expected_counts_answered_or_dialled_calls_with_candidates_the_caller_can_see(env):
    asha, meena = env["people"]["asha"].id, env["people"]["meena"].id
    env["db"]["candidates"].insert_many([
        {"_id": "hers", "profile": {}, "phone_key": "9000011111", "assigned_staff_id": asha},
        {"_id": "meenas", "profile": {}, "phone_key": "9000022222", "assigned_staff_id": meena},
    ])
    call(env, "asha", "outgoing", "+919000011111", ist(9, 0), 40)  # her candidate, dialled: counts
    call(env, "asha", "incoming", "+919000011111", ist(9, 30), 25)  # her candidate, answered: counts
    call(env, "asha", "outgoing", "+919000011111", ist(9, 45), 0)  # dialled, no answer: still asked, counts
    call(env, "asha", "outgoing", "+919000022222", ist(10, 0), 30)  # Meena's candidate: not asked
    call(env, "asha", "outgoing", "+919000099999", ist(10, 30), 30)  # not a candidate: not asked
    call(env, "asha", "missed", "+919000011111", ist(11, 0))  # missed: nothing to ask
    call(env, "asha", "rejected", "+919000011111", ist(11, 10))  # declined: nothing to ask
    call(env, "kumar", "outgoing", "+919000022222", ist(11, 30), 50)  # a manager sees every candidate
    call(env, "kumar", "outgoing", "+919000099999", ist(12, 0), 50)  # still not a candidate
    body = get(env, "kumar", "/team").json()
    assert row(body, "Asha")["outcomes_expected"] == 3
    assert row(body, "Kumar")["outcomes_expected"] == 1
    assert row(body, "Meena")["outcomes_expected"] == 0
    assert row(body, "Asha")["outcomes_logged"] == 0 and row(body, "Asha")["outcomes"] == {}


def test_outcomes_are_counted_by_kind_and_only_candidate_calls_count_as_logged(env):
    asha = env["people"]["asha"].id
    env["db"]["candidates"].insert_one({"_id": "hers", "profile": {}, "phone_key": "9000011111", "assigned_staff_id": asha})
    call(env, "asha", "outgoing", "+919000011111", ist(9, 0), 40, disposition="interested")  # her candidate
    call(env, "asha", "outgoing", "+919000011111", ist(9, 30), 0, disposition="not_reachable")  # her candidate
    call(env, "asha", "outgoing", "+919000011111", ist(9, 45), 30)  # her candidate, nothing recorded
    call(env, "asha", "outgoing", "+919000099999", ist(10, 0), 30, disposition="interested")  # not a candidate
    call(env, "asha", "incoming", "+919000088888", ist(10, 30), 20, disposition="wrong_number")  # not a candidate
    call(env, "asha", "outgoing", "+919000077777", ist(11, 0), 15)  # not a candidate, nothing recorded
    asha_row = row(get(env, "kumar", "/team").json(), "Asha")
    # Every classified call is in the breakdown, whoever it was with.
    assert asha_row["outcomes"] == {"interested": 2, "not_reachable": 1, "wrong_number": 1}
    # The share that is held against a recruiter is still measured on their candidates' calls alone.
    assert asha_row["outcomes_expected"] == 3 and asha_row["outcomes_logged"] == 2
    assert row(get(env, "kumar", "/team").json(), "Meena")["outcomes"] == {}


def test_a_recruiters_report_lists_their_calls_and_who_is_still_waiting(env):
    seed(env)
    body = get(env, "kumar", f"/team/{env['people']['asha'].id}?period=today").json()
    assert body["staff"]["calls"] == 9

    recent = body["recent_calls"]
    assert [entry["started_at"] for entry in recent][:2] == ["2026-12-04T07:10:00Z", "2026-12-04T06:50:00Z"], "newest first"
    assert recent[0]["phone_e164"] is None and recent[0]["direction"] == "missed"
    first_dial = next(entry for entry in recent if entry["started_at"] == "2026-12-04T03:45:00Z")
    assert first_dial == {
        "phone_e164": "+919000011111", "direction": "outgoing", "started_at": "2026-12-04T03:45:00Z",
        "duration_sec": 120, "outcome": "interested", "candidate_name": "Priya N", "recording_status": "uploaded",
    }

    assert body["open_missed"] == [
        {"phone_e164": "+919000033333", "missed_at": "2026-12-04T05:30:00Z", "due_at": "2026-12-04T07:30:00Z", "candidate_name": "Arjun K"},
        {"phone_e164": "+919000077777", "missed_at": "2026-12-04T03:30:00Z", "due_at": "2026-12-04T05:30:00Z", "candidate_name": None},
        {"phone_e164": "+919000033333", "missed_at": "2026-12-04T03:00:00Z", "due_at": "2026-12-04T05:00:00Z", "candidate_name": "Arjun K"},
    ]


def test_a_quiet_recruiters_report_is_empty_not_missing(env):
    body = get(env, "kumar", f"/team/{env['people']['meena'].id}").json()
    assert body["staff"]["calls"] == 0 and body["recent_calls"] == [] and body["open_missed"] == []


@pytest.mark.parametrize(
    ("number", "masked"),
    [
        ("+91 98400 11234", "+91 •••••• 1234"),
        ("+919840011234", "+91 •••••• 1234"),
        ("919840011234", "+91 •••••• 1234"),
        ("9840011234", "•••••• 1234"),
        ("+971 50 123 4567", "+971 •••••• 4567"),
        ("", None),
        (None, None),
        ("12", None),
    ],
)
def test_phone_numbers_are_masked(number, masked):
    assert team._mask(number) == masked
