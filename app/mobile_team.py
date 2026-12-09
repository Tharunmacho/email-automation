"""Team numbers for a manager's phone: what the app's Team and Staff screens draw.

`GET /api/mobile/team` and `GET /api/mobile/team/{user_id}` answer, under the
device token like every other phone endpoint, with the JSON the app's
`TeamReport` and `StaffReport` decode (`core-data/.../data/admin/AdminModels.kt`
in the PlaceDesk Calls app). Everything is worked out from what the phones
uploaded (`mobile_calls`), the phones themselves (`mobile_devices`) and the
CRM's callbacks (`app.api.routes.callback_task_items`).

Who appears follows the CRM's rule for reading calls
(`mobile_calls._visible_user_ids`): an administrator sees every employee, a
manager their branch's staff and themselves. A recruiter's phone gets 403; the
team view is a manager's.

Periods and chart slots are Indian time and mirror the phone's own Reports
screen (`CallStats.windowStart` and `CallStats.buckets`): today from midnight,
the last 7 days, or the last 28 days, each including today.

Every instant is sent as UTC with a `Z` (`2026-12-04T10:00:00Z`): the app reads
them with `Instant.parse`, which older Android releases refuse with an offset.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app import mobile_calls as mobile
from app import mobile_desk
from app.api.routes import callback_task_items
from app.db.users import STAFF_ROLE

router = APIRouter(prefix="/api/mobile", tags=["mobile"])

#: How many days before today each period starts.
PERIOD_DAYS = {"today": 0, "week": 6, "month": 27}
PERIOD_PATTERN = "^(today|week|month)$"
#: A missed call should be returned within this; past it, the app shows it overdue.
MISSED_RETURN_WITHIN = timedelta(hours=2)
RECENT_CALLS = 50
#: The calls the phone asks an outcome for: answered or dialled, not missed or declined.
_ASKED_DIRECTIONS = ("outgoing", "incoming")
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


# --------------------------------------------------------------------------- #
#  Small readers
# --------------------------------------------------------------------------- #
def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        # Stored by this API, so already UTC; pymongo drops the zone on read.
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _instant(value) -> Optional[str]:
    """UTC with a `Z`, which every Android release's `Instant.parse` accepts."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _started(call: dict) -> datetime:
    return _utc(call.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc)


def _duration(call: dict) -> int:
    try:
        return max(0, int(call.get("duration_sec") or 0))
    except (TypeError, ValueError):
        return 0


def _closes_missed(call: dict) -> bool:
    """The app's rule: any outgoing call to the number, or any call that connected."""
    return call.get("direction") == "outgoing" or _duration(call) > 0


def _mask(phone: Optional[str]) -> Optional[str]:
    """`+91 •••••• 1234`, or None when there is no usable number.

    The country code is shown only when it can be told apart: written with a
    space after it (`+971 50 …`), or a 12-digit Indian number. Anything else
    keeps just the last four digits rather than guess where the code ends.
    """
    raw = (phone or "").strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 4:
        return None
    match = re.match(r"^\+(\d{1,3})[\s\-().]", raw)
    if match:
        country = match.group(1)
    elif len(digits) == 12 and digits.startswith("91"):
        country = "91"
    else:
        country = ""
    return f"+{country} •••••• {digits[-4:]}" if country else f"•••••• {digits[-4:]}"


# --------------------------------------------------------------------------- #
#  Who, and when
# --------------------------------------------------------------------------- #
def _team(user) -> list:
    """Everyone whose numbers this phone's user may see, themselves included.

    Staff are refused: a recruiter's phone has their own Reports screen, and
    the CRM never shows one recruiter another's calls.
    """
    if user.role == STAFF_ROLE:
        raise HTTPException(status_code=403, detail="The team view is for managers and administrators.")
    visible = mobile._visible_user_ids({"id": user.id, "role": user.role})
    if visible is None:
        people = mobile.users.list_employees(include_inactive=False)
    else:
        people = [person for person in (mobile.users.get(user_id) for user_id in sorted(visible)) if person]
    # Payroll-only accounts can never sign a phone in; listing them would only
    # ever add "phone not linked" rows nobody can act on.
    team = {person.id: person for person in people if person.active and person.crm_access}
    team.setdefault(user.id, user)
    return sorted(team.values(), key=lambda person: (person.name or person.email or "").lower())


def _window(period: str, now: datetime) -> tuple[datetime, datetime]:
    """The period's first instant and today's local midnight (`CallStats.windowStart`)."""
    local_now = now.astimezone(mobile.LOCAL_ZONE)
    today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=PERIOD_DAYS[period]), today


def _calls_between(user_ids: Iterable[str], start: datetime, now: datetime) -> list[dict]:
    ids = sorted(set(user_ids))
    if not ids:
        return []
    return list(mobile._calls().find({"user_id": {"$in": ids}, "started_at": {"$gte": start, "$lte": now}}))


def _buckets(calls: list[dict], period: str, today: datetime) -> list[dict]:
    """The chart's slots, exactly as `CallStats.buckets` draws them on the phone."""
    zone = mobile.LOCAL_ZONE

    def bucket(label: str, inside) -> dict:
        hit = [call for call in calls if inside(_started(call).astimezone(zone))]
        return {"label": label, "total": len(hit), "connected": sum(1 for call in hit if _duration(call) > 0)}

    if period == "today":
        return [
            bucket(str(hour if hour <= 12 else hour - 12),
                   lambda t, hour=hour: t.date() == today.date() and hour <= t.hour < hour + 2)
            for hour in range(8, 20, 2)
        ]
    if period == "week":
        days = [(today - timedelta(days=back)).date() for back in range(6, -1, -1)]
        return [bucket(_WEEKDAYS[day.weekday()], lambda t, day=day: t.date() == day) for day in days]
    slots = []
    for back in range(3, -1, -1):
        end = today + timedelta(days=1) - timedelta(weeks=back)
        start = end - timedelta(weeks=1)
        slots.append(bucket(f"W{4 - back}", lambda t, start=start, end=end: start <= t < end))
    return slots


# --------------------------------------------------------------------------- #
#  The figures
# --------------------------------------------------------------------------- #
def _missed_follow_up(mine: list[dict], team_calls: list[dict]) -> list[tuple[dict, Optional[datetime]]]:
    """Each call this person missed, and when the team first got back to that number after it.

    A later outgoing call to the number, or a later answered call from it, by
    anyone on the team, returns the missed call. Every missed call counts on
    its own, as the contract words it: three missed calls from one candidate
    and one call back are three returned. Withheld numbers cannot be returned
    and are left out of both counts.
    """
    missed = [call for call in mine if call.get("direction") == "missed" and call.get("phone_normalized")]
    numbers = {call["phone_normalized"] for call in missed}
    closers: dict[str, list[datetime]] = defaultdict(list)
    for call in team_calls:
        key = call.get("phone_normalized")
        if key in numbers and _closes_missed(call):
            closers[key].append(_started(call))
    result = []
    for call in missed:
        later = [at for at in closers[call["phone_normalized"]] if at > _started(call)]
        result.append((call, min(later) if later else None))
    return result


def _device_state(user_id: str, devices: list[dict]) -> tuple[str, Optional[str]]:
    mine = [device for device in devices if device.get("user_id") == user_id]
    live = [device for device in mine if not device.get("revoked")]
    pool = live or mine
    seen = [_utc(device.get("last_seen_at")) for device in pool if device.get("last_seen_at")]
    last_seen = _instant(max(seen)) if seen else None
    if live:
        return "approved", last_seen
    return ("revoked" if mine else "unlinked"), last_seen


class CandidateNumbers:
    """Which numbers belong to candidates, and to whose: one query for the whole team.

    Built from the stored `phone_key` of every candidate any of the period's
    answered or dialled calls reached (`phone_key $in`).
    """

    def __init__(self, calls: list[dict]):
        keys = sorted({
            call["phone_normalized"] for call in calls
            if call.get("direction") in _ASKED_DIRECTIONS and call.get("phone_normalized")
        })
        self.everyone: set[str] = set()
        self.by_owner: dict[str, set[str]] = defaultdict(set)
        if not keys:
            return
        rows = mobile_desk._candidates().find({"phone_key": {"$in": keys}}, {"phone_key": 1, "assigned_staff_id": 1})
        for row in rows:
            key = row.get("phone_key")
            if not key:
                continue
            self.everyone.add(key)
            if row.get("assigned_staff_id"):
                self.by_owner[row["assigned_staff_id"]].add(key)

    def visible_to(self, person) -> set[str]:
        """A recruiter's own candidates' numbers; anyone else sees every candidate."""
        return self.by_owner.get(person.id, set()) if person.role == STAFF_ROLE else self.everyone


def _asked_calls(person, mine: list[dict], numbers: CandidateNumbers) -> list[dict]:
    """Calls the phone asks an outcome for by itself: answered or dialled, with a candidate this person can see.

    The fair base for "few outcomes logged": calls with family, colleagues or
    another recruiter's candidate are never asked about, so they are not held
    against anyone. An outcome can still be added to any of those by hand; it
    is counted in `_outcome_counts`, not against this base.
    """
    theirs = numbers.visible_to(person)
    return [
        call for call in mine
        if call.get("direction") in _ASKED_DIRECTIONS and call.get("phone_normalized") in theirs
    ]


def _outcome_counts(mine: list[dict]) -> dict[str, int]:
    """How this person's calls were classified: every call with an outcome, counted by outcome."""
    return dict(Counter(call["disposition"] for call in mine if call.get("disposition")))


def _overdue_callbacks() -> Counter:
    return Counter(task.get("staff_id") for task in callback_task_items(None) if task.get("state") == "overdue")


def _performance(
    person,
    mine: list[dict],
    team_calls: list[dict],
    devices: list[dict],
    overdue: Counter,
    numbers: CandidateNumbers,
    period: str,
    today: datetime,
) -> tuple[dict, list[dict]]:
    """One `StaffPerformance` row, and the missed calls still waiting on that person."""
    follow_up = _missed_follow_up(mine, team_calls)
    returned = [(missed, back) for missed, back in follow_up if back is not None]
    still_open = [missed for missed, back in follow_up if back is None]
    waits = [(back - _started(missed)).total_seconds() / 60 for missed, back in returned]
    status, last_seen = _device_state(person.id, devices)
    last_call = max((_started(call) for call in mine), default=None)
    asked = _asked_calls(person, mine, numbers)
    row = {
        "user_id": person.id,
        "name": person.name or person.email or "",
        "phone_masked": _mask(person.phone),
        "calls": len(mine),
        "connected": sum(1 for call in mine if _duration(call) > 0),
        "talk_sec": sum(_duration(call) for call in mine),
        "outgoing": sum(1 for call in mine if call.get("direction") == "outgoing"),
        "incoming": sum(1 for call in mine if call.get("direction") == "incoming"),
        "missed": sum(1 for call in mine if call.get("direction") == "missed"),
        "declined": sum(1 for call in mine if call.get("direction") == "rejected"),
        "not_answered": sum(1 for call in mine if call.get("direction") == "outgoing" and _duration(call) == 0),
        "missed_open": len(still_open),
        "missed_returned": len(returned),
        "avg_callback_min": round(sum(waits) / len(waits)) if waits else None,
        "callbacks_overdue": overdue.get(person.id, 0),
        "outcomes_logged": sum(1 for call in asked if call.get("disposition")),
        "outcomes_expected": len(asked),
        "outcomes": _outcome_counts(mine),
        "recordings_uploaded": sum(1 for call in mine if call.get("recording")),
        "last_call_at": _instant(last_call),
        "device_last_seen_at": last_seen,
        "device_status": status,
        "buckets": _buckets(mine, period, today),
    }
    return row, still_open


def _report(user, period: str) -> tuple[list, dict[str, dict], dict[str, list[dict]], dict[str, list[dict]]]:
    """Every visible person's row, their calls in the period, and their open missed calls."""
    now = mobile._now()
    people = _team(user)
    start, today = _window(period, now)
    ids = [person.id for person in people]
    team_calls = _calls_between(ids, start, now)
    by_user: dict[str, list[dict]] = defaultdict(list)
    for call in team_calls:
        by_user[call.get("user_id")].append(call)
    devices = list(mobile._devices().find({"user_id": {"$in": ids}}, {"token_hash": 0})) if ids else []
    overdue = _overdue_callbacks()
    numbers = CandidateNumbers(team_calls)
    rows: dict[str, dict] = {}
    open_missed: dict[str, list[dict]] = {}
    for person in people:
        rows[person.id], open_missed[person.id] = _performance(
            person, by_user[person.id], team_calls, devices, overdue, numbers, period, today,
        )
    return people, rows, by_user, open_missed


def _candidate_names(keys: Iterable[Optional[str]]) -> dict[str, str]:
    """Candidate names by `phone_key`; the most recently updated record wins, as on the phone."""
    wanted = sorted({key for key in keys if key})
    if not wanted:
        return {}
    rows = (
        mobile_desk._candidates()
        .find({"phone_key": {"$in": wanted}}, {"phone_key": 1, "profile.full_name": 1, "profile.email": 1, "updated_at": 1})
        .sort("updated_at", -1)
    )
    names: dict[str, str] = {}
    for row in rows:
        key = row.get("phone_key")
        profile = row.get("profile") or {}
        name = profile.get("full_name") or profile.get("email")
        if key and name and key not in names:
            names[key] = name
    return names


# --------------------------------------------------------------------------- #
#  Endpoints
# --------------------------------------------------------------------------- #
@router.get("/team")
def team_report(
    period: str = Query(default="today", pattern=PERIOD_PATTERN),
    ctx: dict = Depends(mobile.current_device),
) -> dict:
    """`TeamReport`: one row per person the device user may see, quiet ones included."""
    people, rows, _calls, _open = _report(ctx["user"], period)
    return {"period": period, "staff": [rows[person.id] for person in people]}


@router.get("/team/{user_id}")
def team_member_report(
    user_id: str,
    period: str = Query(default="today", pattern=PERIOD_PATTERN),
    ctx: dict = Depends(mobile.current_device),
) -> dict:
    """`StaffReport`: one person's row, their newest calls, and the missed calls they still owe."""
    people, rows, by_user, open_missed = _report(ctx["user"], period)
    if user_id not in rows:
        raise HTTPException(status_code=404, detail="Not on your team")
    recent = sorted(by_user[user_id], key=_started, reverse=True)[:RECENT_CALLS]
    still_open = sorted(open_missed[user_id], key=_started, reverse=True)
    names = _candidate_names(call.get("phone_normalized") for call in [*recent, *still_open])
    return {
        "staff": rows[user_id],
        "recent_calls": [
            {
                "phone_e164": call.get("phone_number") or None,
                "direction": call.get("direction") or "unknown",
                "started_at": _instant(_started(call)),
                "duration_sec": _duration(call),
                "outcome": call.get("disposition") or None,
                "candidate_name": names.get(call.get("phone_normalized")),
                "recording_status": "uploaded" if call.get("recording") else "none",
            }
            for call in recent
        ],
        "open_missed": [
            {
                "phone_e164": missed.get("phone_number") or None,
                "missed_at": _instant(_started(missed)),
                "due_at": _instant(_started(missed) + MISSED_RETURN_WITHIN),
                "candidate_name": names.get(missed.get("phone_normalized")),
            }
            for missed in still_open
        ],
    }
