"""Call tracking for administrators: every call the team's phones logged, as a dashboard.

    GET /api/calls/analytics   figures, charts and one row per person for a date range
    GET /api/calls/log         the calls themselves, newest first, filtered and paged
    GET /api/calls/log.csv     the same calls as a spreadsheet

Super Admin only (`require_admin`). The phones upload every call to
`mobile_calls` (`app.mobile_calls`); nothing here writes.

The words mean what the phone's own Team report means by them
(`app.mobile_team`), so the CRM and the app never disagree about a number:

* **picked**: the call connected, `duration_sec > 0`, whichever way it went.
  A missed or declined call is stored with no talk time even when the phone
  sent how long it rang (`mobile_calls.talk_and_ring`), so it is never picked.
* **not picked**: every other call, split by why:
    - `not_answered`, dialled by the recruiter and nobody answered;
    - `missed`, rang on the recruiter's phone and nobody answered;
    - `declined`, rang and the recruiter turned it down.
* **pick-up rate**: picked / calls.
* A missed call is **returned** once anyone on the team rang that number, or
  took a call from it that connected, after it was missed, even on a later
  day than the range shows.

Days are Indian days (`mobile_calls.LOCAL_ZONE`), like the rest of the CRM.
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from app import mobile_calls as mobile
from app import mobile_desk
from app import mobile_team as team
from app.api.routes import require_admin
from app.logging_config import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/api/calls", tags=["call-tracking"])

ZONE = mobile.LOCAL_ZONE
#: The longest range one request may cover.
MAX_RANGE_DAYS = 366
#: Past this many days the time chart counts by week rather than by day.
DAILY_UP_TO_DAYS = 62
#: How many missed calls still waiting the dashboard lists.
WAITING_LIST = 12
#: A spreadsheet export stops here rather than build a file nobody can open.
CSV_ROW_LIMIT = 20_000

STATUSES = ("picked", "not_answered", "missed", "declined")
STATUS_LABELS = {
    "picked": "Picked",
    "not_answered": "Not answered",
    "missed": "Missed",
    "declined": "Declined",
}
DIRECTION_LABELS = {
    "outgoing": "Outgoing",
    "incoming": "Incoming",
    "missed": "Incoming",
    "rejected": "Incoming",
    "unknown": "Unknown",
}
OUTCOME_LABELS = {
    "interested": "Interested",
    "callback": "Call back",
    "not_interested": "Not interested",
    "not_reachable": "Not reachable",
    "wrong_number": "Wrong number",
    "dnd": "Do not disturb",
}
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


# --------------------------------------------------------------------------- #
#  Reading one call
# --------------------------------------------------------------------------- #
def status_of(call: dict) -> str:
    """Picked, or why not: the one word every count and filter below rests on."""
    if team._duration(call) > 0:
        return "picked"
    direction = call.get("direction")
    if direction == "rejected":
        return "declined"
    if direction in ("missed", "incoming"):
        return "missed"
    return "not_answered"


def _outcome_label(key: str) -> str:
    return OUTCOME_LABELS.get(key) or key.replace("_", " ").capitalize()


def _local(call: dict) -> datetime:
    return team._started(call).astimezone(ZONE)


# --------------------------------------------------------------------------- #
#  The range
# --------------------------------------------------------------------------- #
def _today() -> date:
    return mobile._now().astimezone(ZONE).date()


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, ZONE).astimezone(timezone.utc)


def resolve_range(date_from: Optional[date], date_to: Optional[date]) -> tuple[date, date]:
    """The days asked for, the last seven (today included) when none are."""
    last = date_to or _today()
    first = date_from or (last - timedelta(days=6))
    if first > last:
        raise HTTPException(status_code=422, detail="The start date is after the end date.")
    if (last - first).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(status_code=422, detail=f"Choose a range of {MAX_RANGE_DAYS} days or less.")
    return first, last


def _calls_in(first: date, last: date, user_id: Optional[str] = None) -> list[dict]:
    query: dict = {"started_at": {"$gte": _day_start(first), "$lt": _day_start(last + timedelta(days=1))}}
    if user_id:
        query["user_id"] = user_id
    return list(mobile._calls().find(query, {"notes": 0}))


def _returners(missed: list[dict]) -> list[dict]:
    """Every call that could have returned one of these missed calls, by anyone, up to now."""
    numbers = sorted({call["phone_normalized"] for call in missed if call.get("phone_normalized")})
    if not numbers:
        return []
    since = min(team._started(call) for call in missed)
    return list(mobile._calls().find(
        {"phone_normalized": {"$in": numbers}, "started_at": {"$gt": since}},
        {"phone_normalized": 1, "direction": 1, "duration_sec": 1, "started_at": 1},
    ))


# --------------------------------------------------------------------------- #
#  The figures
# --------------------------------------------------------------------------- #
def figures(calls: list[dict]) -> dict:
    """Counts for one set of calls: the stat tiles, and every row of the staff table."""
    statuses = Counter(status_of(call) for call in calls)
    picked = statuses["picked"]
    talk = sum(team._duration(call) for call in calls)
    total = len(calls)
    return {
        "calls": total,
        "picked": picked,
        "not_picked": total - picked,
        "not_answered": statuses["not_answered"],
        "missed": statuses["missed"],
        "declined": statuses["declined"],
        "outgoing": sum(1 for call in calls if call.get("direction") == "outgoing"),
        "incoming": sum(1 for call in calls if call.get("direction") in ("incoming", "missed", "rejected")),
        "pickup_rate": round(picked / total, 4) if total else None,
        "talk_sec": talk,
        "avg_talk_sec": round(talk / picked) if picked else None,
        "longest_sec": max((team._duration(call) for call in calls), default=0),
        "recordings": sum(1 for call in calls if call.get("recording")),
        "with_outcome": sum(1 for call in calls if call.get("disposition")),
    }


def _missed_figures(follow_up: list[tuple[dict, Optional[datetime]]]) -> dict:
    returned = [(missed, back) for missed, back in follow_up if back is not None]
    waits = [(back - team._started(missed)).total_seconds() / 60 for missed, back in returned]
    return {
        "missed_returned": len(returned),
        "missed_open": len(follow_up) - len(returned),
        "avg_return_min": round(sum(waits) / len(waits)) if waits else None,
    }


def _granularity(first: date, last: date) -> str:
    days = (last - first).days + 1
    if days == 1:
        return "hour"
    return "day" if days <= DAILY_UP_TO_DAYS else "week"


def _slots(first: date, last: date, granularity: str) -> list[dict]:
    """Every slot in the range, empty ones included, so a quiet day still shows as one."""
    if granularity == "hour":
        return [
            {"key": f"{first.isoformat()}T{hour:02d}", "label": _hour_label(hour), "start": first.isoformat()}
            for hour in range(24)
        ]
    if granularity == "day":
        days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
        return [
            {"key": day.isoformat(), "label": f"{day.day} {_MONTHS[day.month - 1]}",
             "weekday": _WEEKDAYS[day.weekday()], "start": day.isoformat()}
            for day in days
        ]
    monday = first - timedelta(days=first.weekday())
    slots = []
    while monday <= last:
        start = max(monday, first)
        slots.append({"key": monday.isoformat(), "label": f"{start.day} {_MONTHS[start.month - 1]}",
                      "start": start.isoformat()})
        monday += timedelta(days=7)
    return slots


def _slot_key(call: dict, granularity: str) -> str:
    when = _local(call)
    if granularity == "hour":
        return f"{when.date().isoformat()}T{when.hour:02d}"
    if granularity == "day":
        return when.date().isoformat()
    return (when.date() - timedelta(days=when.weekday())).isoformat()


def _hour_label(hour: int) -> str:
    suffix = "am" if hour < 12 else "pm"
    return f"{(hour % 12) or 12} {suffix}"


def _series(calls: list[dict], slots: list[dict], granularity: str) -> list[dict]:
    picked: Counter = Counter()
    total: Counter = Counter()
    for call in calls:
        key = _slot_key(call, granularity)
        total[key] += 1
        if status_of(call) == "picked":
            picked[key] += 1
    return [
        {**slot, "calls": total[slot["key"]], "picked": picked[slot["key"]],
         "not_picked": total[slot["key"]] - picked[slot["key"]]}
        for slot in slots
    ]


def _heatmap(calls: list[dict]) -> list[dict]:
    """Calls by weekday and hour: when the team rings, and when people pick up."""
    cells: dict[tuple[int, int], list[int]] = defaultdict(lambda: [0, 0])
    for call in calls:
        when = _local(call)
        cell = cells[(when.weekday(), when.hour)]
        cell[0] += 1
        if status_of(call) == "picked":
            cell[1] += 1
    return [
        {"weekday": weekday, "hour": hour, "calls": counts[0], "picked": counts[1]}
        for (weekday, hour), counts in sorted(cells.items())
    ]


def _outcomes(calls: list[dict]) -> list[dict]:
    counts = Counter(call["disposition"] for call in calls if call.get("disposition"))
    rows = [{"key": key, "label": _outcome_label(key), "count": count} for key, count in counts.most_common()]
    unlogged = sum(1 for call in calls if status_of(call) == "picked" and not call.get("disposition"))
    if unlogged:
        rows.append({"key": "none", "label": "No outcome logged", "count": unlogged})
    return rows


def _people(calls: list[dict], user_id: Optional[str]) -> list:
    """Who the staff table lists: everyone who can carry a phone, and anyone who called.

    Quiet people are listed with zeroes on purpose: "who is not calling" is the
    question a team table exists to answer.
    """
    users = mobile.users
    if user_id:
        person = users.get(user_id)
        if not person:
            raise HTTPException(status_code=404, detail="No such user")
        return [person]
    found = {person.id: person for person in users.list_employees(include_inactive=False) if person.crm_access}
    for caller in {call.get("user_id") for call in calls} - set(found):
        person = users.get(caller) if caller else None
        if person:
            found[person.id] = person
    return sorted(found.values(), key=lambda person: (person.name or person.email or "").lower())


def _candidates_for(numbers: Iterable[Optional[str]]) -> dict[str, dict]:
    """The candidate behind each number, by `phone_key`: the most recently updated record wins."""
    wanted = sorted({number for number in numbers if number})
    if not wanted:
        return {}
    rows = (
        mobile_desk._candidates()
        .find({"phone_key": {"$in": wanted}},
              {"phone_key": 1, "profile.full_name": 1, "profile.email": 1, "candidate_code": 1, "updated_at": 1})
        .sort("updated_at", -1)
    )
    found: dict[str, dict] = {}
    for row in rows:
        key = row.get("phone_key")
        if not key or key in found:
            continue
        profile = row.get("profile") or {}
        found[key] = {
            "id": str(row["_id"]),
            "name": profile.get("full_name") or profile.get("email") or "Unnamed candidate",
            "code": row.get("candidate_code") or "",
        }
    return found


def _overdue_callbacks() -> Counter:
    try:
        return team._overdue_callbacks()
    except Exception as exc:  # noqa: BLE001 - one missing figure is no reason to fail the page
        log.warning("Call tracking could not count overdue callbacks: %s", exc)
        return Counter()


def _staff_rows(people: list, calls: list[dict], follow_up, slots, granularity) -> list[dict]:
    by_user: dict[str, list[dict]] = defaultdict(list)
    for call in calls:
        by_user[call.get("user_id")].append(call)
    follow_by_user: dict[str, list] = defaultdict(list)
    for missed, back in follow_up:
        follow_by_user[missed.get("user_id")].append((missed, back))
    ids = [person.id for person in people]
    devices = list(mobile._devices().find({"user_id": {"$in": ids}}, {"token_hash": 0})) if ids else []
    overdue = _overdue_callbacks()
    numbers = team.CandidateNumbers(calls)
    rows = []
    for person in people:
        mine = by_user[person.id]
        device_status, last_seen = team._device_state(person.id, devices)
        asked = team._asked_calls(person, mine, numbers)
        trend = _series(mine, slots, granularity)
        rows.append({
            "user_id": person.id,
            "name": person.name or person.email or "",
            "email": person.email or "",
            "role": person.role,
            "branch": person.branch or "",
            "active": bool(person.active),
            "device_status": device_status,
            "device_last_seen_at": last_seen,
            "last_call_at": team._instant(max((team._started(call) for call in mine), default=None)),
            "callbacks_overdue": overdue.get(person.id, 0),
            "outcomes_logged": sum(1 for call in asked if call.get("disposition")),
            "outcomes_expected": len(asked),
            "trend": [slot["calls"] for slot in trend],
            **figures(mine),
            **_missed_figures(follow_by_user[person.id]),
        })
    return rows


def _waiting(follow_up, people_by_id: dict, limit: int = WAITING_LIST) -> list[dict]:
    """Missed calls nobody has returned yet, the longest waiting first."""
    still_open = sorted(
        (missed for missed, back in follow_up if back is None),
        key=team._started,
    )
    candidates = _candidates_for(missed.get("phone_normalized") for missed in still_open[:limit])
    rows = []
    for missed in still_open[:limit]:
        person = people_by_id.get(missed.get("user_id"))
        rows.append({
            "id": missed["_id"],
            "missed_at": team._instant(team._started(missed)),
            "phone_number": missed.get("phone_number") or "",
            "contact_name": missed.get("contact_name"),
            "candidate": candidates.get(missed.get("phone_normalized")),
            "user_id": missed.get("user_id"),
            "user_name": (person.name if person else None) or missed.get("user_name") or "",
        })
    return rows


@router.get("/analytics")
def call_analytics(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    user_id: Optional[str] = Query(default=None, max_length=64),
    _admin: dict = Depends(require_admin),
) -> dict:
    """Everything the Call Tracking page draws, for one range and optionally one person."""
    first, last = resolve_range(date_from, date_to)
    calls = _calls_in(first, last, user_id)
    days = (last - first).days + 1
    previous = _calls_in(first - timedelta(days=days), first - timedelta(days=1), user_id)

    missed = [call for call in calls if call.get("direction") == "missed" and call.get("phone_normalized")]
    follow_up = team._missed_follow_up(missed, _returners(missed))

    granularity = _granularity(first, last)
    slots = _slots(first, last, granularity)
    people = _people(calls, user_id)
    staff = _staff_rows(people, calls, follow_up, slots, granularity)
    return {
        "range": {
            "from": first.isoformat(),
            "to": last.isoformat(),
            "days": days,
            "granularity": granularity,
            "previous_from": (first - timedelta(days=days)).isoformat(),
            "previous_to": (first - timedelta(days=1)).isoformat(),
        },
        "user_id": user_id,
        "totals": {**figures(calls), **_missed_figures(follow_up)},
        "previous": figures(previous),
        "series": _series(calls, slots, granularity),
        "heatmap": _heatmap(calls),
        "outcomes": _outcomes(calls),
        "staff": staff,
        "waiting": _waiting(follow_up, {person.id: person for person in people}),
        "phones": {
            "linked": sum(1 for row in staff if row["device_status"] == "approved"),
            "people": len(staff),
        },
    }


# --------------------------------------------------------------------------- #
#  The call log
# --------------------------------------------------------------------------- #
_INCOMING = ["incoming", "missed", "rejected"]


def _status_filter(status: str) -> dict:
    connected = {"duration_sec": {"$gt": 0}}
    silent = {"$or": [{"duration_sec": {"$lte": 0}}, {"duration_sec": None}]}
    if status == "picked":
        return connected
    if status == "not_picked":
        return silent
    if status == "declined":
        return {**silent, "direction": "rejected"}
    if status == "missed":
        return {**silent, "direction": {"$in": ["missed", "incoming"]}}
    return {**silent, "direction": {"$nin": ["rejected", "missed", "incoming"]}}  # not_answered


def _log_query(
    first: date, last: date, user_id: Optional[str], status: Optional[str],
    direction: Optional[str], outcome: Optional[str], search: Optional[str],
) -> Optional[dict]:
    """The Mongo filter for the log, or None when the search can match nothing."""
    clauses: list[dict] = [
        {"started_at": {"$gte": _day_start(first), "$lt": _day_start(last + timedelta(days=1))}},
    ]
    if user_id:
        clauses.append({"user_id": user_id})
    if status:
        clauses.append(_status_filter(status))
    if direction == "outgoing":
        clauses.append({"direction": "outgoing"})
    elif direction == "incoming":
        clauses.append({"direction": {"$in": _INCOMING}})
    if outcome == "none":
        clauses.append({"$or": [{"disposition": None}, {"disposition": ""}]})
    elif outcome:
        clauses.append({"disposition": outcome})
    text = (search or "").strip()
    if text:
        digits = re.sub(r"\D", "", text)
        if len(digits) >= 3 and len(digits) >= len(text.replace(" ", "").replace("+", "")) - 1:
            clauses.append({"phone_normalized": {"$regex": re.escape(digits[-10:])}})
        else:
            pattern = {"$regex": re.escape(text), "$options": "i"}
            keys = [
                row["phone_key"] for row in mobile_desk._candidates().find(
                    {"profile.full_name": pattern, "phone_key": {"$ne": None}}, {"phone_key": 1},
                ).limit(500) if row.get("phone_key")
            ]
            options: list[dict] = [{"contact_name": pattern}, {"user_name": pattern}]
            if keys:
                options.append({"phone_normalized": {"$in": keys}})
            clauses.append({"$or": options})
    return {"$and": clauses}


def _log_rows(rows: list[dict]) -> list[dict]:
    candidates = _candidates_for(row.get("phone_normalized") for row in rows)
    names: dict[str, str] = {}
    items = []
    for row in rows:
        user_id = row.get("user_id") or ""
        if user_id not in names:
            person = mobile.users.get(user_id) if user_id else None
            names[user_id] = (person.name if person else None) or row.get("user_name") or ""
        status = status_of(row)
        items.append({
            "id": row["_id"],
            "started_at": team._instant(team._started(row)),
            "user_id": user_id,
            "user_name": names[user_id],
            "direction": row.get("direction") or "unknown",
            "phone_number": row.get("phone_number") or "",
            "contact_name": row.get("contact_name"),
            "candidate": candidates.get(row.get("phone_normalized")),
            "duration_sec": team._duration(row),
            "status": status,
            "outcome": row.get("disposition") or None,
            "outcome_label": _outcome_label(row["disposition"]) if row.get("disposition") else None,
            "notes": row.get("notes") or None,
            "has_recording": bool(row.get("recording")),
        })
    return items


LOG_STATUS_PATTERN = "^(picked|not_picked|not_answered|missed|declined)$"


@router.get("/log")
def call_log(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    user_id: Optional[str] = Query(default=None, max_length=64),
    status: Optional[str] = Query(default=None, pattern=LOG_STATUS_PATTERN),
    direction: Optional[str] = Query(default=None, pattern="^(outgoing|incoming)$"),
    outcome: Optional[str] = Query(default=None, max_length=50),
    q: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=25, ge=1, le=100),
    skip: int = Query(default=0, ge=0),
    _admin: dict = Depends(require_admin),
) -> dict:
    """The calls in the range, newest first, with the candidate each one reached."""
    first, last = resolve_range(date_from, date_to)
    query = _log_query(first, last, user_id, status, direction, outcome, q)
    total = mobile._calls().count_documents(query)
    rows = list(mobile._calls().find(query).sort("started_at", -1).skip(skip).limit(limit))
    return {"total": total, "items": _log_rows(rows)}


def _csv_duration(seconds: int) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}:{secs:02d}"


@router.get("/log.csv")
def call_log_csv(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    user_id: Optional[str] = Query(default=None, max_length=64),
    status: Optional[str] = Query(default=None, pattern=LOG_STATUS_PATTERN),
    direction: Optional[str] = Query(default=None, pattern="^(outgoing|incoming)$"),
    outcome: Optional[str] = Query(default=None, max_length=50),
    q: Optional[str] = Query(default=None, max_length=100),
    _admin: dict = Depends(require_admin),
) -> Response:
    """The filtered call log as a CSV file, the newest call first."""
    first, last = resolve_range(date_from, date_to)
    query = _log_query(first, last, user_id, status, direction, outcome, q)
    rows = _log_rows(list(mobile._calls().find(query).sort("started_at", -1).limit(CSV_ROW_LIMIT)))
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Date", "Time", "Staff", "Direction", "Number", "Candidate", "Candidate ID",
                     "Status", "Duration", "Outcome", "Notes", "Recording"])
    for row in rows:
        when = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00")).astimezone(ZONE)
        candidate = row["candidate"] or {}
        writer.writerow([
            when.strftime("%Y-%m-%d"), when.strftime("%H:%M"), row["user_name"],
            DIRECTION_LABELS.get(row["direction"], row["direction"]), row["phone_number"],
            candidate.get("name") or row["contact_name"] or "", candidate.get("code") or "",
            STATUS_LABELS[row["status"]], _csv_duration(row["duration_sec"]),
            row["outcome_label"] or "", (row["notes"] or "").replace("\n", " "),
            "Yes" if row["has_recording"] else "No",
        ])
    filename = f"calls-{first.isoformat()}-to-{last.isoformat()}.csv"
    return Response(
        # A byte-order mark, so Excel opens Tamil and Hindi names as text.
        content="﻿" + out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
