"""The attendance workflows an employee actually performs, end to end.

Three of them, each of which had a hole before:

Early check-in — the backend refused an unapproved early punch and the request
that would have approved it could not be made from the app at all.

Extra OT — the approval chain existed and nothing could reach it, and only
approved minutes may ever be paid.

Planned duty — rostering one Sunday used to roster every later Sunday too, and
mark each one absent.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from unittest.mock import patch

import mongomock
import pytest

# The attendance routes import their auth dependencies from the main API, which
# registers the attendance router at the end of its own import. Load the owner
# first so this module does not enter from the circular end.
from app.api.routes import app as _app  # noqa: F401
from fastapi import HTTPException

from app.attendance.api import (
    create_duty_plan,
    decide_extra_ot as decide_extra_ot_route,
    delete_duty_plan as delete_duty_plan_route,
    list_duty_plans,
    list_extra_ot,
    record_punch,
    request_extra_ot as request_extra_ot_route,
)
from app.attendance.models import (
    DutyPlanRequest,
    ExtraOTDecision,
    ExtraOTRequest,
    PermissionDecision,
    PermissionRequest,
    PunchRequest,
    Shift,
)
from app.attendance.repository import AttendanceRepository
from app.attendance.service import AttendanceService
from app.db.users import ADMIN_ROLE, FINANCE_MANAGER_ROLE, MANAGER_ROLE, STAFF_ROLE, User

STAFF = {"id": "staff-1", "role": STAFF_ROLE}
MANAGER = {"id": "manager-1", "role": MANAGER_ROLE}
ADMIN = {"id": "admin-1", "role": ADMIN_ROLE}
FINANCE = {"id": "finance-1", "role": FINANCE_MANAGER_ROLE}


class FakeUsers:
    def __init__(self):
        self.members = {
            "staff-1": User(id="staff-1", email="one@example.com", name="One Person",
                            role=STAFF_ROLE, staff_code="AE001"),
            "manager-1": User(id="manager-1", email="mgr@example.com", name="Manager One",
                              role=MANAGER_ROLE, staff_code="AE900"),
            "admin-1": User(id="admin-1", email="admin@example.com", name="Admin",
                            role=ADMIN_ROLE),
            "finance-1": User(id="finance-1", email="finance@example.com", name="Finance",
                              role=FINANCE_MANAGER_ROLE, staff_code="AE901"),
        }

    def list_finance_managers(self, include_inactive=False):
        return [self.members["finance-1"]]

    def get(self, user_id):
        return self.members.get(user_id)

    def list_employees(self, include_inactive=False):
        return [m for m in self.members.values() if m.role in {STAFF_ROLE, MANAGER_ROLE}]

    def list_staff(self, include_inactive=False):
        return [self.members["staff-1"]]

    def list_assignable_staff(self):
        return [self.members["staff-1"]]


@pytest.fixture()
def env():
    repository = AttendanceRepository(mongomock.MongoClient()["attendance-workflows"])
    service = AttendanceService(repository)
    with patch("app.attendance.api.users", FakeUsers()), \
         patch("app.attendance.api.service", return_value=service), \
         patch("app.attendance.api.AttendanceRepository", return_value=repository), \
         patch("app.attendance.api.check_on_site", return_value=None):
        # Office radius is covered in test_attendance_sites; these punch from anywhere.
        yield service


# --------------------------------------------------------------------------- #
#  Workflow A — early check-in
# --------------------------------------------------------------------------- #
def test_an_early_punch_is_recorded_without_an_approved_request(env):
    """Hours are flexible, so a 09:00 arrival needs no permission at all."""
    early = PunchRequest(
        action="check_in", idempotency_key="early-1",
        occurred_at=datetime(2026, 10, 5, 3, 30, tzinfo=timezone.utc),  # 09:00 IST
    )
    event, created = env.punch("staff-1", early, allow_recorded_time=True)
    assert created is True
    assert event["action"] == "check_in"


def test_the_full_early_check_in_workflow(env):
    """Request -> approve -> punch early -> credited as coverage."""
    # Asked and approved before the shift starts. The clock is pinned so the
    # test reads the same on any day it runs.
    with patch("app.attendance.service.datetime") as clock:
        clock.now.return_value = datetime(2026, 10, 5, 2, 0, tzinfo=timezone.utc)  # 07:30 IST
        permission = env.request_permission("staff-1", PermissionRequest(
            attendance_date=date(2026, 10, 5),
            kind="early_check_in",
            requested_minutes=60,
            reason="Client interview at 09:00",
        ))
        assert permission["status"] == "pending"
        # The minutes survive: `early_check_in` is a timed permission, not a full day.
        assert permission["requested_minutes"] == 60

        decided = env.decide_permission(
            permission["id"], PermissionDecision(approved=True, reason="Approved"), "manager-1",
        )
    assert decided["status"] == "approved"

    event, created = env.punch(
        "staff-1",
        PunchRequest(action="check_in", idempotency_key="early-ok",
                     occurred_at=datetime(2026, 10, 5, 3, 30, tzinfo=timezone.utc)),
        allow_recorded_time=True,
    )
    assert created is True
    env.punch(
        "staff-1",
        PunchRequest(action="check_out", idempotency_key="early-out",
                     occurred_at=datetime(2026, 10, 5, 12, 30, tzinfo=timezone.utc)),
        allow_recorded_time=True,
    )

    day = env.day("staff-1", date(2026, 10, 5))
    # 09:00 to 18:00 IST: eight hours of work after the break.
    assert day["actual_covered_minutes"] == 480
    assert day["uncovered_minutes"] == 0


def _punch_day(env, day: date, check_in: datetime, check_out: datetime) -> None:
    for action, at in (("check_in", check_in), ("check_out", check_out)):
        env.punch(
            "staff-1",
            PunchRequest(action=action, idempotency_key=f"{day}-{action}", occurred_at=at),
            allow_recorded_time=True,
        )


def _ask_days_later(env, day: date, kind: str, minutes: int = 0) -> dict:
    """File a request three days after its date, long after the shift ended."""
    with patch("app.attendance.service.datetime") as clock:
        clock.now.return_value = datetime(day.year, day.month, day.day + 3, 6, 0, tzinfo=timezone.utc)
        return env.request_permission("staff-1", PermissionRequest(
            attendance_date=day, kind=kind, requested_minutes=minutes, reason="Asked for afterwards",
        ))


@pytest.mark.parametrize("kind", ["late", "early_exit", "early_check_in", "work_from_home"])
def test_a_permission_can_be_requested_after_its_day(env, kind):
    """Any permission can be asked for after the day; the approvers decide."""
    permission = _ask_days_later(env, date(2026, 12, 5), kind, minutes=65)
    assert permission["status"] == "pending"


def test_a_late_permission_asked_for_afterwards_changes_the_day_once_approved(env):
    """Saturday 5 Dec 2026: 65 minutes late, asked for on the Tuesday after."""
    saturday = date(2026, 12, 5)
    # 11:05 to 19:00 IST: 65 minutes short, as late arrival can only be made up
    # by staying past 19:00.
    _punch_day(env, saturday, datetime(2026, 12, 5, 5, 35, tzinfo=timezone.utc),
               datetime(2026, 12, 5, 13, 30, tzinfo=timezone.utc))
    assert env.day("staff-1", saturday)["uncovered_minutes"] == 65

    permission = _ask_days_later(env, saturday, "late", minutes=65)
    assert env.day("staff-1", saturday)["uncovered_minutes"] == 65  # pending changes nothing

    env.decide_permission(permission["id"], PermissionDecision(approved=True, reason="Approved"), "manager-1")
    after = env.day("staff-1", saturday)
    assert after["approved_actual_minutes"] == 65
    assert after["uncovered_minutes"] == 0
    assert after["status"] == "PP"


def test_an_early_exit_can_be_requested_after_checking_out(env):
    """Leaving first and asking afterwards is allowed; approval covers the time."""
    friday = date(2026, 12, 4)
    # 10:00 to 18:00 IST: an hour short.
    _punch_day(env, friday, datetime(2026, 12, 4, 4, 30, tzinfo=timezone.utc),
               datetime(2026, 12, 4, 12, 30, tzinfo=timezone.utc))
    permission = _ask_days_later(env, friday, "early_exit", minutes=60)
    env.decide_permission(permission["id"], PermissionDecision(approved=True, reason="Approved"), "manager-1")
    assert env.day("staff-1", friday)["uncovered_minutes"] == 0


# --------------------------------------------------------------------------- #
#  Requests decided after their date
# --------------------------------------------------------------------------- #
def _ask_in_time(env, day: date, kind: str) -> dict:
    """File a request at 09:00 IST on its own day, inside every request window."""
    with patch("app.attendance.service.datetime") as clock:
        clock.now.return_value = datetime(day.year, day.month, day.day, 3, 30, tzinfo=timezone.utc)
        return env.request_permission("staff-1", PermissionRequest(
            attendance_date=day, kind=kind, reason="Asked for on the day",
        ))


def _decide_a_week_later(env, permission: dict, day: date) -> dict:
    with patch("app.attendance.service.datetime") as clock:
        clock.now.return_value = datetime(day.year, day.month, day.day + 7, 6, 0, tzinfo=timezone.utc)
        return env.decide_permission(
            permission["id"], PermissionDecision(approved=True, reason="Approved late"), "manager-1",
        )


def test_work_from_home_can_be_approved_after_its_date_and_counts(env):
    """A request left waiting past the shift is still approvable, and pays the day."""
    monday = date(2026, 9, 7)
    assert env.day("staff-1", monday)["status"] == "A"

    decided = _decide_a_week_later(env, _ask_in_time(env, monday, "work_from_home"), monday)

    assert decided["status"] == "approved"
    day = env.day("staff-1", monday)
    assert day["status"] == "WFH"
    assert day["unpaid_minutes"] == 0
    assert day["uncovered_minutes"] == 0


def test_an_approved_work_from_home_on_a_weekly_off_reads_wfh(env):
    """A Sunday worked from home shows as worked, not as the weekly off."""
    env.repository.set_employee_policy("staff-1", {"weekly_off_pattern": "sunday"})
    sunday = date(2026, 9, 6)
    permission = _ask_in_time(env, sunday, "work_from_home")
    assert env.day("staff-1", sunday)["status"] == "WO"  # still only pending

    _decide_a_week_later(env, permission, sunday)

    day = env.day("staff-1", sunday)
    assert day["status"] == "WFH"
    assert day["unpaid_minutes"] == 0
    # Only that Sunday: the next one is still off.
    assert env.day("staff-1", date(2026, 9, 13))["status"] == "WO"


def test_an_approved_official_duty_on_a_holiday_reads_od(env):
    env.repository.set_calendar_day({"employee_id": "staff-1", "attendance_date": "2026-09-08",
                                     "status": "H", "reason": "Festival"})
    _decide_a_week_later(env, _ask_in_time(env, date(2026, 9, 8), "official_duty"), date(2026, 9, 8))
    assert env.day("staff-1", date(2026, 9, 8))["status"] == "OD"


def test_approved_leave_still_outranks_a_work_from_home(env):
    """Leave is a decision somebody made; a duty approval does not erase it."""
    env.repository.set_calendar_day({"employee_id": "staff-1", "attendance_date": "2026-09-09",
                                     "status": "UL", "reason": "Leave"})
    _decide_a_week_later(env, _ask_in_time(env, date(2026, 9, 9), "work_from_home"), date(2026, 9, 9))
    assert env.day("staff-1", date(2026, 9, 9))["status"] == "UL"


# --------------------------------------------------------------------------- #
#  Workflow B — extra OT
# --------------------------------------------------------------------------- #
def test_a_staff_request_is_approved_by_a_manager(env):
    created = request_extra_ot_route(
        ExtraOTRequest(attendance_date=date(2026, 10, 5), requested_minutes=60,
                       reason="Shipment deadline"),
        user=STAFF,
    )
    assert created["status"] == "pending"

    decided = decide_extra_ot_route(
        created["request"]["id"],
        ExtraOTDecision(approved=True, reason="Approved for payroll"),
        approver=MANAGER,
    )
    # Extra OT also needs the finance manager.
    assert decided["request"]["status"] == "pending"
    decided = decide_extra_ot_route(
        created["request"]["id"],
        ExtraOTDecision(approved=True, reason="Approved for payroll"),
        approver=FINANCE,
    )
    assert decided["request"]["status"] == "approved"
    assert decided["request"]["decided_by"] == "finance-1"
    assert decided["request"]["approvals"]["manager"]["by"] == "manager-1"


def test_a_manager_request_needs_an_administrator(env):
    """The escalation requirement 7 asks for, enforced on the decision."""
    created = request_extra_ot_route(
        ExtraOTRequest(attendance_date=date(2026, 10, 5), requested_minutes=90,
                       reason="Weekend release"),
        user=MANAGER,
    )
    with pytest.raises(HTTPException) as refused:
        decide_extra_ot_route(
            created["request"]["id"],
            ExtraOTDecision(approved=True, reason="Approving my own"),
            approver=MANAGER,
        )
    assert refused.value.status_code == 403

    decide_extra_ot_route(
        created["request"]["id"],
        ExtraOTDecision(approved=True, reason="Approved"),
        approver=ADMIN,
    )
    decided = decide_extra_ot_route(
        created["request"]["id"],
        ExtraOTDecision(approved=True, reason="Approved"),
        approver=FINANCE,
    )
    assert decided["request"]["status"] == "approved"


def test_only_approved_minutes_are_counted_for_payroll(env):
    for minutes, decision in ((60, True), (90, None), (30, False)):
        created = request_extra_ot_route(
            ExtraOTRequest(attendance_date=date(2026, 10, 5), requested_minutes=minutes,
                           reason="Work"),
            user=STAFF,
        )
        if decision is not None:
            for approver in (MANAGER, FINANCE) if decision else (MANAGER,):
                decide_extra_ot_route(
                    created["request"]["id"],
                    ExtraOTDecision(approved=decision, reason="Reviewed"),
                    approver=approver,
                )

    counted = env.repository.approved_extra_ot_minutes(
        "staff-1", date(2026, 10, 1), date(2026, 10, 31),
    )
    assert counted == 60


def test_a_decision_cannot_be_taken_twice(env):
    created = request_extra_ot_route(
        ExtraOTRequest(attendance_date=date(2026, 10, 5), requested_minutes=60, reason="Work"),
        user=STAFF,
    )
    decide_extra_ot_route(
        created["request"]["id"], ExtraOTDecision(approved=True, reason="Yes"), approver=MANAGER,
    )
    with pytest.raises(HTTPException) as refused:
        decide_extra_ot_route(
            created["request"]["id"], ExtraOTDecision(approved=False, reason="Changed my mind"),
            approver=MANAGER,
        )
    assert refused.value.status_code == 409


def test_staff_see_their_own_requests_and_managers_see_the_roster(env):
    request_extra_ot_route(
        ExtraOTRequest(attendance_date=date(2026, 10, 5), requested_minutes=60, reason="Work"),
        user=STAFF,
    )
    request_extra_ot_route(
        ExtraOTRequest(attendance_date=date(2026, 10, 6), requested_minutes=45, reason="Work"),
        user=MANAGER,
    )

    own = list_extra_ot(2026, 10, employee_id=None, user=STAFF)
    assert {row["employee_id"] for row in own["items"]} == {"staff-1"}

    roster = list_extra_ot(2026, 10, employee_id=None, user=ADMIN)
    assert {row["employee_id"] for row in roster["items"]} == {"staff-1", "manager-1"}


# --------------------------------------------------------------------------- #
#  Workflow D — planned Sunday duty
# --------------------------------------------------------------------------- #
def test_planning_a_sunday_makes_only_that_sunday_a_working_day(env):
    env.repository.set_employee_policy("staff-1", {"weekly_off_pattern": "sunday"})

    create_duty_plan(
        DutyPlanRequest(employee_id="staff-1", attendance_date=date(2026, 9, 6),
                        reason="Peak week"),
        admin=ADMIN,
    )

    assert env.day("staff-1", date(2026, 9, 6))["status"] != "WO"
    for untouched in (date(2026, 9, 13), date(2026, 9, 20), date(2026, 10, 4)):
        assert env.day("staff-1", untouched)["status"] == "WO", untouched


def test_a_planned_sunday_is_punchable_and_fully_calculated(env):
    env.repository.set_employee_policy("staff-1", {"weekly_off_pattern": "sunday"})
    create_duty_plan(
        DutyPlanRequest(employee_id="staff-1", attendance_date=date(2026, 9, 6), reason="Peak"),
        admin=ADMIN,
    )

    record_punch(
        PunchRequest(action="check_in", idempotency_key="sun-in", employee_id="staff-1",
                     occurred_at=datetime(2026, 9, 6, 4, 30, tzinfo=timezone.utc)),
        user=ADMIN,
    )
    record_punch(
        PunchRequest(action="check_out", idempotency_key="sun-out", employee_id="staff-1",
                     occurred_at=datetime(2026, 9, 6, 13, 30, tzinfo=timezone.utc)),
        user=ADMIN,
    )

    day = env.day("staff-1", date(2026, 9, 6))
    assert day["status"] == "P"
    assert day["required_shift_minutes"] == 480
    assert day["actual_covered_minutes"] == 480
    assert day["uncovered_minutes"] == 0


def test_a_duty_plan_can_carry_its_own_hours(env):
    create_duty_plan(
        DutyPlanRequest(
            employee_id="staff-1", attendance_date=date(2026, 9, 6),
            shift=Shift(start=time(8, 0), end=time(14, 0), break_minutes=30),
            reason="Half day",
        ),
        admin=ADMIN,
    )
    assert env.day("staff-1", date(2026, 9, 6))["required_shift_minutes"] == 330


def test_a_duty_plan_is_listed_and_removable(env):
    env.repository.set_employee_policy("staff-1", {"weekly_off_pattern": "sunday"})
    created = create_duty_plan(
        DutyPlanRequest(employee_id="staff-1", attendance_date=date(2026, 9, 6), reason="Peak"),
        admin=ADMIN,
    )
    listed = list_duty_plans(2026, 9, employee_id="staff-1", user=ADMIN)
    assert [row["id"] for row in listed["items"]] == [created["duty_plan"]["id"]]

    delete_duty_plan_route(created["duty_plan"]["id"], admin=ADMIN)
    assert list_duty_plans(2026, 9, employee_id="staff-1", user=ADMIN)["items"] == []
    # And the date goes back to being a weekly off.
    assert env.day("staff-1", date(2026, 9, 6))["status"] == "WO"


def test_removing_a_plan_that_does_not_exist_is_a_404(env):
    with pytest.raises(HTTPException) as refused:
        delete_duty_plan_route("no-such-plan", admin=ADMIN)
    assert refused.value.status_code == 404


def test_replanning_a_date_supersedes_the_previous_plan(env):
    create_duty_plan(
        DutyPlanRequest(employee_id="staff-1", attendance_date=date(2026, 9, 6), reason="First"),
        admin=ADMIN,
    )
    create_duty_plan(
        DutyPlanRequest(employee_id="staff-1", attendance_date=date(2026, 9, 6), reason="Revised"),
        admin=ADMIN,
    )
    plans = list_duty_plans(2026, 9, employee_id="staff-1", user=ADMIN)["items"]
    assert len(plans) == 1
    assert plans[0]["reason"] == "Revised"


def test_a_rolling_shift_change_is_not_a_duty_plan(env):
    """The regression: a shift change must not roster every later weekly off."""
    env.repository.set_employee_policy("staff-1", {"weekly_off_pattern": "sunday"})
    env.repository.assign_shift({
        "employee_id": "staff-1",
        "effective_from": "2026-09-01",
        "shift": Shift().model_dump(),
        "reason": "New hours",
    })
    for sunday in (date(2026, 9, 6), date(2026, 9, 13), date(2026, 12, 27)):
        assert env.day("staff-1", sunday)["status"] == "WO", sunday
    # And it is not listed as planned duty, because it is not.
    assert list_duty_plans(2026, 9, employee_id="staff-1", user=ADMIN)["items"] == []
