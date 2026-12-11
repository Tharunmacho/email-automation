"""Phase 1 of the phone link: call outcomes, callback times, and what the phone lists.

`POST /api/mobile/outcomes` (`app.mobile_desk`), the `callback_at` time it sets
on a candidate, and how that time drives the CRM's Tasks page, the bell, and
the phone's own candidate and task lists.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app, current_user  # before the mobile modules: they import from routes
import app.mobile_calls as mobile
from app.core import security
from app.db.repository import CandidateRepository
from app.db.users import UserRepository



@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(security, "_ITERATIONS", 1_000)
    client = mongomock.MongoClient(tz_aware=True)
    db = client["mobile"]
    users = UserRepository(collection=client["users"]["users"])
    people = {
        "ravi": users.create("ravi@adira.test", "pw", name="Ravi", role="staff", branch="Mount Road", phone="+91 98400 12345"),
        "asha": users.create("asha@adira.test", "pw", name="Asha", role="staff", branch="Royapettah"),
        "kumar": users.create("kumar@adira.test", "pw", name="Kumar", role="manager", branch="Royapettah"),
    }
    candidates = CandidateRepository(db["candidates"])
    with patch("app.mobile_calls.users", users), \
         patch("app.mobile_calls.get_db", return_value=db), \
         patch("app.mobile_desk._candidates", return_value=db["candidates"]), \
         patch("app.api.routes.repo", return_value=candidates):
        yield {"client": TestClient(app), "db": db, "people": people}
    app.dependency_overrides.clear()


def token(env, who: str) -> str:
    return mobile.issue_device_token(env["people"][who], f"dev-{who}", "Nokia G21", "0.3.0")["token"]


def now() -> datetime:
    return datetime.now(timezone.utc)


def add_candidate(env, _id, owner="ravi", **fields):
    doc = {
        "_id": _id,
        # Typed in by staff, so the CRM's model needs no CV behind it.
        "source": "manual",
        "assigned_staff_id": env["people"][owner].id,
        "assigned_staff_name": env["people"][owner].name,
        "profile": {"full_name": f"Candidate {_id}", "phone": "+91 90000 11111"},
        "phone_key": "9000011111",
        "evaluation_status": "pending",
        "created_at": now() - timedelta(days=3),
        "updated_at": now() - timedelta(days=1),
    }
    doc.update(fields)
    env["db"]["candidates"].insert_one(doc)
    return doc


def add_call(env, client_call_id, owner="ravi", **fields):
    doc = {
        "_id": client_call_id,
        "client_call_id": client_call_id,
        "user_id": env["people"][owner].id,
        "direction": "outgoing",
        "phone_number": "+919000011111",
        "phone_normalized": "9000011111",
        "started_at": now() - timedelta(minutes=5),
        "duration_sec": 95,
        "disposition": None,
        "notes": None,
        "follow_up_at": None,
    }
    doc.update(fields)
    env["db"][mobile.CALLS].insert_one(doc)
    return doc


def post(env, who, **body):
    return env["client"].post("/api/mobile/outcomes", json=body, headers={"X-Api-Key": token(env, who)})


def stored(env, _id):
    return env["db"]["candidates"].find_one({"_id": _id})


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


# --------------------------------------------------------------------------- #
#  The verdict
# --------------------------------------------------------------------------- #
def test_interested_shortlists_tags_the_call_and_writes_history_like_the_crm(env):
    add_candidate(env, "c1")
    add_call(env, "call-1")
    response = post(env, "ravi", client_call_id="call-1", candidate_id="c1", outcome="interested", note="Wants Dubai")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["candidate"]["id"] == "c1"
    assert body["candidate"]["evaluation_status"] == "shortlisted"
    assert body["candidate"]["callback_at"] is None and body["task"] is None

    doc = stored(env, "c1")
    assert doc["evaluation_status"] == "shortlisted"
    assert doc["evaluation_notes"] == "Phone call: Interested · Wants Dubai"
    entry = doc["evaluation_history"][-1]
    assert entry["action"] == "evaluated" and entry["status"] == "shortlisted"
    assert entry["by_user_name"] == "Ravi" and entry["by_role"] == "staff"
    assert doc["evaluated_by"] == env["people"]["ravi"].id

    call = env["db"][mobile.CALLS].find_one({"_id": "call-1"})
    assert call["disposition"] == "interested"
    assert call["notes"] == "Wants Dubai"
    assert call["follow_up_at"] is None


def test_callback_sets_the_time_and_answers_with_the_task(env):
    add_candidate(env, "c1")
    add_call(env, "call-1")
    when = (now() + timedelta(days=1)).replace(microsecond=0)
    response = post(env, "ravi", client_call_id="call-1", candidate_id="c1", outcome="callback", callback_at=when.isoformat())
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["candidate"]["evaluation_status"] == "callback"
    assert parse(body["candidate"]["callback_at"]) == when
    task = body["task"]
    assert task["candidate_id"] == "c1" and task["state"] == "scheduled"
    assert parse(task["due_at"]) == when
    assert parse(task["overdue_at"]) == when + timedelta(hours=24)
    assert task["staff_id"] == env["people"]["ravi"].id

    assert stored(env, "c1")["evaluation_notes"].startswith("Phone call: Call back ")
    call = env["db"][mobile.CALLS].find_one({"_id": "call-1"})
    assert call["disposition"] == "callback"
    assert call["follow_up_at"].replace(tzinfo=timezone.utc) == when


def test_callback_remark_names_the_local_date_and_time(env):
    add_candidate(env, "c1")
    response = post(env, "ravi", candidate_id="c1", outcome="callback", callback_at="2030-01-02T17:30:00+05:30")
    assert response.status_code == 200, response.text
    assert stored(env, "c1")["evaluation_notes"] == "Phone call: Call back 2 Jan, 5:30 PM"


def test_a_time_without_an_offset_is_indian_time(env):
    add_candidate(env, "c1")
    response = post(env, "ravi", candidate_id="c1", outcome="callback", callback_at="2030-01-02T10:00:00")
    assert response.status_code == 200, response.text
    assert parse(response.json()["candidate"]["callback_at"]) == datetime(2030, 1, 2, 4, 30, tzinfo=timezone.utc)


def test_no_answer_retries_in_two_hours_unless_a_time_is_picked(env):
    add_candidate(env, "c1")
    before = now()
    response = post(env, "ravi", candidate_id="c1", outcome="not_reachable")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["candidate"]["evaluation_status"] == "callback"
    retry = parse(body["candidate"]["callback_at"])
    assert before + timedelta(hours=2) - timedelta(seconds=5) <= retry <= now() + timedelta(hours=2)
    assert body["task"]["state"] == "scheduled"
    assert stored(env, "c1")["evaluation_notes"].startswith("Phone call: No answer, retry ")

    picked = (now() + timedelta(hours=5)).replace(microsecond=0)
    body = post(env, "ravi", candidate_id="c1", outcome="not_reachable", callback_at=picked.isoformat()).json()
    assert parse(body["candidate"]["callback_at"]) == picked


def test_wrong_number_puts_the_candidate_on_hold_and_ends_the_callback(env):
    add_candidate(env, "c1", evaluation_status="callback", callback_at=now() + timedelta(hours=1))
    body = post(env, "ravi", candidate_id="c1", outcome="wrong_number").json()
    assert body["candidate"]["evaluation_status"] == "on_hold"
    assert body["candidate"]["callback_at"] is None and body["task"] is None
    assert stored(env, "c1")["callback_at"] is None
    assert stored(env, "c1")["evaluation_notes"] == "Phone call: Wrong number"


def test_not_interested_rejects(env):
    add_candidate(env, "c1", evaluation_status="callback")
    body = post(env, "ravi", candidate_id="c1", outcome="not_interested").json()
    assert body["candidate"]["evaluation_status"] == "rejected" and body["task"] is None


@pytest.mark.parametrize(
    ("current", "outcome", "expected"),
    [
        ("interviewing", "interested", "interviewing"),
        ("hired", "interested", "hired"),
        ("shortlisted", "callback", "shortlisted"),
        ("interviewing", "not_reachable", "interviewing"),
        ("hired", "wrong_number", "hired"),
        ("hired", "not_interested", "hired"),
        # A refusal still ends a shortlist or an interview.
        ("shortlisted", "not_interested", "rejected"),
        ("interviewing", "not_interested", "rejected"),
        # Not advanced: the phone's verdict stands.
        ("rejected", "interested", "shortlisted"),
        ("on_hold", "callback", "callback"),
    ],
)
def test_a_phone_call_never_moves_an_advanced_candidate_backwards(env, current, outcome, expected):
    add_candidate(env, "c1", evaluation_status=current)
    body = {"candidate_id": "c1", "outcome": outcome}
    if outcome == "callback":
        body["callback_at"] = (now() + timedelta(hours=3)).isoformat()
    response = post(env, "ravi", **body)
    assert response.status_code == 200, response.text
    assert stored(env, "c1")["evaluation_status"] == expected


def test_an_advanced_candidate_still_gets_the_callback_task(env):
    add_candidate(env, "c1", evaluation_status="interviewing")
    when = now() + timedelta(hours=3)
    body = post(env, "ravi", candidate_id="c1", outcome="callback", callback_at=when.isoformat()).json()
    assert body["candidate"]["evaluation_status"] == "interviewing"
    assert body["task"] is not None and body["task"]["state"] == "scheduled"


def test_the_score_on_file_is_kept(env):
    add_candidate(env, "c1", evaluation_score=4)
    post(env, "ravi", candidate_id="c1", outcome="interested")
    assert stored(env, "c1")["evaluation_score"] == 4


# --------------------------------------------------------------------------- #
#  Finding the candidate
# --------------------------------------------------------------------------- #
def test_someone_elses_candidate_is_404_and_untouched(env):
    add_candidate(env, "c-asha", owner="asha")
    response = post(env, "ravi", candidate_id="c-asha", outcome="interested")
    assert response.status_code == 404
    assert stored(env, "c-asha")["evaluation_status"] == "pending"


def test_an_unknown_candidate_is_404(env):
    assert post(env, "ravi", candidate_id="nobody", outcome="interested").status_code == 404


def test_a_manager_records_on_anyone_on_the_desk(env):
    add_candidate(env, "c1", owner="ravi")
    response = post(env, "kumar", candidate_id="c1", outcome="interested")
    assert response.status_code == 200, response.text
    entry = stored(env, "c1")["evaluation_history"][-1]
    assert entry["by_user_name"] == "Kumar" and entry["by_role"] == "manager"


def test_by_number_the_newest_candidate_in_scope_wins(env):
    add_candidate(env, "old", updated_at=now() - timedelta(days=5))
    add_candidate(env, "new", updated_at=now() - timedelta(hours=1))
    add_candidate(env, "theirs", owner="asha", updated_at=now())
    body = post(env, "ravi", phone_number="+91 90000 11111", outcome="interested").json()
    assert body["candidate"]["id"] == "new"
    assert stored(env, "old")["evaluation_status"] == "pending"
    assert stored(env, "theirs")["evaluation_status"] == "pending"


def test_by_number_a_profile_without_a_stored_key_is_found_as_written(env):
    add_candidate(env, "bot", phone_key=None, profile={"full_name": "Bot lead"}, waId="919000022222")
    body = post(env, "ravi", phone_number="+919000022222", outcome="interested").json()
    assert body["candidate"]["id"] == "bot"


def test_an_unknown_number_still_tags_the_call(env):
    add_candidate(env, "c1")
    add_call(env, "call-1", phone_number="+919999900000", phone_normalized="9999900000")
    response = post(env, "ravi", client_call_id="call-1", phone_number="+919999900000", outcome="wrong_number")
    assert response.status_code == 200, response.text
    assert response.json() == {"candidate": None, "task": None}
    assert env["db"][mobile.CALLS].find_one({"_id": "call-1"})["disposition"] == "wrong_number"
    assert stored(env, "c1")["evaluation_status"] == "pending"


def test_a_call_not_uploaded_yet_is_skipped(env):
    add_candidate(env, "c1")
    response = post(env, "ravi", client_call_id="not-uploaded", candidate_id="c1", outcome="interested")
    assert response.status_code == 200, response.text
    assert env["db"][mobile.CALLS].count_documents({}) == 0


def test_only_the_users_own_call_is_tagged(env):
    add_candidate(env, "c1")
    add_call(env, "call-asha", owner="asha")
    post(env, "ravi", client_call_id="call-asha", candidate_id="c1", outcome="interested")
    assert env["db"][mobile.CALLS].find_one({"_id": "call-asha"})["disposition"] is None


def test_without_a_note_the_calls_own_note_is_kept(env):
    add_candidate(env, "c1")
    add_call(env, "call-1", notes="Typed on the call screen")
    post(env, "ravi", client_call_id="call-1", candidate_id="c1", outcome="interested")
    assert env["db"][mobile.CALLS].find_one({"_id": "call-1"})["notes"] == "Typed on the call screen"


# --------------------------------------------------------------------------- #
#  Refusals
# --------------------------------------------------------------------------- #
def test_refusals_write_nothing(env):
    add_candidate(env, "c1")
    add_call(env, "call-1")
    ago = lambda minutes: (now() - timedelta(minutes=minutes)).isoformat()  # noqa: E731
    assert post(env, "ravi", candidate_id="c1", client_call_id="call-1", outcome="maybe").status_code == 422
    assert post(env, "ravi", candidate_id="c1", client_call_id="call-1", outcome="callback").status_code == 422
    assert post(env, "ravi", candidate_id="c1", client_call_id="call-1", outcome="callback", callback_at=ago(10)).status_code == 422
    assert post(env, "ravi", candidate_id="c1", client_call_id="call-1", outcome="not_reachable", callback_at=ago(10)).status_code == 422
    assert stored(env, "c1")["evaluation_status"] == "pending"
    assert env["db"][mobile.CALLS].find_one({"_id": "call-1"})["disposition"] is None
    # A couple of minutes late is a slow tap, not a mistake.
    assert post(env, "ravi", candidate_id="c1", outcome="callback", callback_at=ago(2)).status_code == 200


def test_a_long_note_is_cut_not_refused(env):
    add_candidate(env, "c1")
    add_call(env, "call-1")
    response = post(env, "ravi", client_call_id="call-1", candidate_id="c1", outcome="interested", note="x" * 1500)
    assert response.status_code == 200
    assert len(env["db"][mobile.CALLS].find_one({"_id": "call-1"})["notes"]) == 1000


def test_needs_a_signed_in_phone(env):
    response = env["client"].post("/api/mobile/outcomes", json={"outcome": "interested"})
    assert response.status_code == 401


# --------------------------------------------------------------------------- #
#  The phone's lists
# --------------------------------------------------------------------------- #
def test_candidate_rows_carry_owner_allocation_verdict_and_callback_times(env):
    t0 = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)
    add_candidate(env, "moved", assigned_at=t0, reassigned_at=t0 + timedelta(days=2), evaluated_at=t0 + timedelta(days=3),
                  callback_at=t0 + timedelta(days=4), updated_at=now())
    add_candidate(env, "fresh", created_at=t0 - timedelta(days=1), updated_at=now() - timedelta(hours=1))
    env["db"]["candidates"].insert_one({"_id": "bare", "profile": {"full_name": "No owner"}, "updated_at": now() - timedelta(days=9)})
    rows = env["client"].get("/api/mobile/candidates", headers={"X-Api-Key": token(env, "kumar")}).json()["items"]
    by_id = {row["id"]: row for row in rows}

    moved = by_id["moved"]
    assert moved["assigned_staff_id"] == env["people"]["ravi"].id
    assert parse(moved["assigned_at"]) == t0 + timedelta(days=2), "the latest move, not the first allocation"
    assert parse(moved["evaluated_at"]) == t0 + timedelta(days=3)
    assert parse(moved["callback_at"]) == t0 + timedelta(days=4)

    assert parse(by_id["fresh"]["assigned_at"]) == t0 - timedelta(days=1), "falls back to when the record was made"
    assert by_id["fresh"]["evaluated_at"] is None and by_id["fresh"]["callback_at"] is None
    assert by_id["bare"]["assigned_staff_id"] == "" and by_id["bare"]["assigned_at"] is None


def walk(env, who, limit):
    """Every page `GET /candidates?after=` hands out to `who`, as lists of ids."""
    pages, after = [], ""
    while after is not None:
        response = env["client"].get("/api/mobile/candidates", params={"limit": limit, "after": after}, headers={"X-Api-Key": token(env, who)})
        assert response.status_code == 200, response.text
        body = response.json()
        pages.append([row["id"] for row in body["items"]])
        after = body["next"]
        assert len(pages) < 50, "the walk never ends"
    return pages


def test_after_walks_through_every_candidate_once_whatever_kind_of_id(env):
    from bson import ObjectId

    for n in range(5):
        add_candidate(env, f"crm-{n}")
    # The WhatsApp bot's records are keyed on an ObjectId, not a string.
    bot_ids = [ObjectId() for _ in range(4)]
    for _id in bot_ids:
        add_candidate(env, _id, owner="asha")
    everyone = sorted([f"crm-{n}" for n in range(5)] + [str(_id) for _id in bot_ids])

    for limit in (1, 2, 3, 4, 5, 8, 9, 10, 2000):
        pages = walk(env, "kumar", limit)
        listed = [_id for page in pages for _id in page]
        assert sorted(listed) == everyone, f"limit {limit}: all of them, none twice"
        assert all(len(page) == limit for page in pages[:-1]), f"limit {limit}: full pages until the last"
        assert pages[-1], f"limit {limit}: no empty page to end on"


def test_a_walk_stays_within_the_recruiters_own_candidates(env):
    from bson import ObjectId

    ravis, ashas = ObjectId(), ObjectId()
    add_candidate(env, "r1")
    add_candidate(env, "r2")
    add_candidate(env, ravis)
    add_candidate(env, "a1", owner="asha")
    add_candidate(env, ashas, owner="asha")
    assert walk(env, "ravi", 2) == [["r1", "r2"], [str(ravis)]]
    assert walk(env, "asha", 1) == [["a1"], [str(ashas)]]


def test_a_candidate_edited_part_way_through_a_walk_is_still_listed(env):
    for n in range(6):
        add_candidate(env, f"c{n}", updated_at=now() - timedelta(days=n + 1))
    headers = {"X-Api-Key": token(env, "ravi")}
    first = env["client"].get("/api/mobile/candidates", params={"limit": 3, "after": ""}, headers=headers).json()
    # Newest-first paging would now put this one on the page already fetched, and miss it.
    not_yet_listed = sorted({f"c{n}" for n in range(6)} - {row["id"] for row in first["items"]})[-1]
    env["db"]["candidates"].update_one({"_id": not_yet_listed}, {"$set": {"updated_at": now()}})
    second = env["client"].get("/api/mobile/candidates", params={"limit": 3, "after": first["next"]}, headers=headers).json()
    assert second["next"] is None
    assert sorted(row["id"] for row in first["items"] + second["items"]) == [f"c{n}" for n in range(6)]


def test_without_after_the_phone_gets_the_newest_as_before(env):
    for n in range(5):
        add_candidate(env, f"c{n}", updated_at=now() - timedelta(hours=n))
    body = env["client"].get("/api/mobile/candidates", params={"limit": 3}, headers={"X-Api-Key": token(env, "ravi")}).json()
    assert [row["id"] for row in body["items"]] == ["c0", "c1", "c2"]
    assert "next" not in body and body["scope"] == "own"


@pytest.mark.parametrize("after", ["c1", "x:c1", "s:", "o:not-an-object-id", "o:"])
def test_an_after_the_crm_never_handed_out_is_refused(env, after):
    add_candidate(env, "c1")
    response = env["client"].get("/api/mobile/candidates", params={"after": after}, headers={"X-Api-Key": token(env, "ravi")})
    assert response.status_code == 422, response.text


def test_a_callback_time_makes_any_candidate_a_task_due_at_that_time(env):
    soon = now() + timedelta(hours=3)
    add_candidate(env, "interviewing", evaluation_status="interviewing", callback_at=soon)
    add_candidate(env, "late", evaluation_status="callback", evaluated_at=now() - timedelta(hours=1),
                  callback_at=now() - timedelta(hours=25))
    add_candidate(env, "plain", evaluation_status="callback", evaluated_at=now() - timedelta(hours=30))
    add_candidate(env, "done", evaluation_status="shortlisted")
    body = env["client"].get("/api/mobile/tasks", headers={"X-Api-Key": token(env, "ravi")}).json()
    items = body["items"]

    assert [item["candidate_id"] for item in items] == ["late", "plain", "interviewing"], "soonest due first"
    late, plain, upcoming = items
    assert late["state"] == "overdue", "a day past the picked time, even though the verdict is an hour old"
    assert plain["state"] == "due" and parse(plain["due_at"]) - parse(plain["marked_at"]) == timedelta(hours=24)
    assert upcoming["state"] == "scheduled"
    assert abs(parse(upcoming["due_at"]) - soon) < timedelta(seconds=1)
    assert all(item["staff_id"] == env["people"]["ravi"].id for item in items)


def test_a_verdict_typed_in_the_crm_keeps_the_phones_callback_time(env):
    """A call back is its own section of the profile: a verdict saved beside it leaves it set."""
    when = now() + timedelta(hours=2)
    add_candidate(env, "c1", evaluation_status="callback", callback_at=when)
    app.dependency_overrides[current_user] = lambda: env["people"]["kumar"].to_public()
    response = env["client"].post("/candidates/c1/evaluate", json={"status": "shortlisted", "notes": "Spoke on WhatsApp"})
    assert response.status_code == 200, response.text
    assert stored(env, "c1")["evaluation_status"] == "shortlisted"
    assert stored(env, "c1")["callback_at"] is not None
    tasks = env["client"].get("/api/mobile/tasks", headers={"X-Api-Key": token(env, "ravi")}).json()["items"]
    assert [task["candidate_id"] for task in tasks] == ["c1"]


def test_marking_a_call_back_done_in_the_crm_closes_it(env):
    add_candidate(env, "c1", evaluation_status="callback", callback_at=now() + timedelta(hours=2))
    app.dependency_overrides[current_user] = lambda: env["people"]["kumar"].to_public()
    response = env["client"].post("/candidates/c1/callback/done", json={"note": "Spoke to him"})
    assert response.status_code == 200, response.text
    assert response.json()["callback"] is None
    assert stored(env, "c1")["callback_at"] is None
    # The unanswered-call verdict it was waiting on now needs a real one.
    assert stored(env, "c1")["evaluation_status"] == "pending"
    assert stored(env, "c1")["callback_history"][-1]["action"] == "done"
    tasks = env["client"].get("/api/mobile/tasks", headers={"X-Api-Key": token(env, "ravi")}).json()["items"]
    assert tasks == []


def test_a_call_back_scheduled_in_the_crm_is_a_task_on_the_phone(env):
    add_candidate(env, "c1", evaluation_status="shortlisted")
    app.dependency_overrides[current_user] = lambda: env["people"]["kumar"].to_public()
    when = (now() + timedelta(days=1)).replace(microsecond=0)
    response = env["client"].post("/candidates/c1/callback", json={"callback_at": when.isoformat(), "note": "After 6 pm"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["callback"]["state"] == "scheduled"
    assert body["callback"]["callback_note"] == "After 6 pm"
    assert body["history"][0]["action"] == "scheduled"
    assert stored(env, "c1")["evaluation_status"] == "shortlisted"  # the verdict is untouched
    tasks = env["client"].get("/api/mobile/tasks", headers={"X-Api-Key": token(env, "ravi")}).json()["items"]
    assert [task["candidate_id"] for task in tasks] == ["c1"]


def test_a_call_back_time_that_has_passed_is_refused(env):
    add_candidate(env, "c1", evaluation_status="shortlisted")
    app.dependency_overrides[current_user] = lambda: env["people"]["kumar"].to_public()
    response = env["client"].post("/candidates/c1/callback", json={"callback_at": (now() - timedelta(hours=3)).isoformat()})
    assert response.status_code == 422


def test_a_fresh_allocation_clears_the_callback_time(env):
    add_candidate(env, "c1", evaluation_status="callback", callback_at=now() + timedelta(hours=2))
    CandidateRepository(env["db"]["candidates"]).assign("c1", env["people"]["asha"].id, "Asha")
    assert stored(env, "c1")["callback_at"] is None


class FakeNotifications:
    sent: list = []

    def record(self, owner, **fields):
        FakeNotifications.sent.append({"owner": owner, **fields})


def test_the_bell_rings_at_the_callback_time(env):
    FakeNotifications.sent = []
    add_candidate(env, "due-now", evaluation_status="interviewing", callback_at=now() - timedelta(minutes=1))
    add_candidate(env, "later", evaluation_status="callback", evaluated_at=now() - timedelta(hours=30),
                  callback_at=now() + timedelta(hours=2))
    add_candidate(env, "old-rule", evaluation_status="callback", evaluated_at=now() - timedelta(hours=30))
    add_candidate(env, "too-soon", evaluation_status="callback", evaluated_at=now() - timedelta(hours=2))
    app.dependency_overrides[current_user] = lambda: env["people"]["kumar"].to_public()
    with patch("app.api.routes.NotificationRepository", FakeNotifications):
        body = env["client"].get("/callbacks/due").json()
    assert sorted(item["candidate_id"] for item in body["items"]) == ["due-now", "old-rule"]
    messages = {sent["candidate_id"]: sent["message"] for sent in FakeNotifications.sent}
    assert "as planned after the last call" in messages["due-now"]
    assert "24 hours ago" in messages["old-rule"]
