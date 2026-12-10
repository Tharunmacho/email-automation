"""The role boundary as the HTTP API actually enforces it.

Profile browsing is shared, while review and modification actions remain
allocated to the owning staff member. Page and action grants still control
access to the admin's console.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.api.routes import _has_action, _has_page, app, current_user
from app.core.models import CandidateProfile, CandidateRecord, SourceEmail, StoredResume


def make_record(candidate_id: str, name: str, staff_id: str | None) -> CandidateRecord:
    return CandidateRecord(
        id=candidate_id,
        profile=CandidateProfile(is_resume=True, confidence=0.9, full_name=name, email=f"{candidate_id}@x.com"),
        resume=StoredResume(
            original_filename=f"{candidate_id}.pdf",
            mime_type="application/pdf",
            size=1024,
            sha256=f"hash-{candidate_id}",
            storage_backend="local",
            storage_key=f"k/{candidate_id}",
        ),
        source_email=SourceEmail(
            message_id=f"m-{candidate_id}",
            thread_id=f"t-{candidate_id}",
            from_addr=f"{candidate_id}@x.com",
        ),
        status="ingested",
        assigned_staff_id=staff_id,
    )


class ScopedRepo:
    """A repository that honours `staff_id` exactly as the real one does."""

    def __init__(self, records):
        self.records = {r.id: r for r in records}
        self.viewed = []
        self.evaluations = []

    def _scope(self, staff_id):
        rows = list(self.records.values())
        return [r for r in rows if r.assigned_staff_id == staff_id] if staff_id else rows

    def get(self, candidate_id):
        return self.records.get(candidate_id)

    def update_profile(self, candidate_id, profile):
        record = self.records.get(candidate_id)
        if record:
            record.profile = profile

    def count(self, query=None, staff_id=None):
        return len(self._scope(staff_id))

    def list_summaries(self, limit=50, skip=0, minimal=False, query=None, staff_id=None, projection=None):
        return [
            {"id": r.id, "profile": {"full_name": r.profile.full_name}, "assigned_staff_id": r.assigned_staff_id}
            for r in self._scope(staff_id)[skip : skip + limit]
        ]

    def mark_viewed(self, candidate_id, staff_id=None):
        self.viewed.append((candidate_id, staff_id))
        return True

    def save_evaluation(self, candidate_id, staff_id, status, score, notes, actor=None, **_callback):
        self.evaluations.append((candidate_id, staff_id, status, score, notes))
        return self.records.get(candidate_id)

    def workload_counts(self):
        return {}


@pytest.fixture
def api():
    """A client whose signed-in role each test chooses."""
    repo = ScopedRepo(
        [
            make_record("cand-mine", "Mine Candidate", "staff-1"),
            make_record("cand-theirs", "Their Candidate", "staff-2"),
        ]
    )

    def sign_in_as(
        role: str,
        user_id: str = "staff-1",
        pages: list[str] | None = None,
        actions: list[str] | None = None,
    ):
        app.dependency_overrides[current_user] = lambda: {
            "id": user_id,
            "email": f"{user_id}@x.com",
            "name": user_id,
            "role": role,
            "pages": pages if pages is not None else ["candidates", "settings"],
            "actions": actions if actions is not None else [],
        }

    with patch("app.api.routes.repo", return_value=repo):
        client = TestClient(app)
        client.sign_in_as = sign_in_as  # type: ignore[attr-defined]
        client.repo = repo  # type: ignore[attr-defined]
        try:
            yield client
        finally:
            app.dependency_overrides.pop(current_user, None)


# --------------------------------------------------------------------------- #
#  Listing
# --------------------------------------------------------------------------- #
def test_staff_listing_shows_only_their_own(api):
    api.sign_in_as("staff", "staff-1")
    body = api.get("/candidates").json()
    assert [row["id"] for row in body["items"]] == ["cand-mine"]
    assert body["total"] == 1


def test_staff_can_browse_all_profiles_before_matching(api):
    api.sign_in_as("staff", "staff-1")
    unallocated = make_record("cand-unallocated", "Unallocated Candidate", None)
    api.repo.records[unallocated.id] = unallocated

    directory = api.get("/candidates?scope=all").json()
    assert {row["id"] for row in directory["items"]} == {
        "cand-mine", "cand-theirs", "cand-unallocated",
    }
    assert directory["total"] == 3
    page = api.get("/candidates?scope=all&skip=1&limit=1").json()
    assert [row["id"] for row in page["items"]] == ["cand-theirs"]
    assert page["total"] == 3
    own_queue = api.get("/candidates?scope=mine").json()
    assert [row["id"] for row in own_queue["items"]] == ["cand-mine"]
    assert own_queue["total"] == 1


def test_staff_cannot_browse_profiles_without_the_candidates_page(api):
    api.sign_in_as("staff", "staff-1", pages=["settings"])
    assert api.get("/candidates?scope=all").status_code == 404
    assert api.get("/candidates/cand-theirs").status_code == 404


def test_admin_listing_shows_everything(api):
    api.sign_in_as("admin", "admin-1")
    body = api.get("/candidates").json()
    assert {row["id"] for row in body["items"]} == {"cand-mine", "cand-theirs"}


def test_job_order_pool_includes_candidates_owned_by_other_staff(api):
    api.sign_in_as("staff", "staff-1", pages=["candidates", "job-orders", "settings"])

    own_queue = api.get("/candidates").json()
    shared_pool = api.get("/job-orders/candidate-pool").json()

    assert [row["id"] for row in own_queue["items"]] == ["cand-mine"]
    assert {row["id"] for row in shared_pool["items"]} == {"cand-mine", "cand-theirs"}
    assert shared_pool["total"] == 2


# --------------------------------------------------------------------------- #
#  Detail
# --------------------------------------------------------------------------- #
def test_staff_can_open_their_own_candidate(api):
    api.sign_in_as("staff", "staff-1")
    assert api.get("/candidates/cand-mine").status_code == 200


@pytest.mark.parametrize("staff_id", ["staff-1", "staff-2", None])
def test_job_order_profile_can_be_read_regardless_of_allocation(api, staff_id):
    api.sign_in_as("staff", "staff-1", pages=["candidates", "job-orders"])
    record = api.repo.get("cand-theirs")
    record.assigned_staff_id = staff_id

    response = api.get("/candidates/cand-theirs?context=job-orders")

    assert response.status_code == 200
    assert response.json()["profile"]["email"] == "cand-theirs@x.com"
    assert record.assigned_staff_id == staff_id
    assert api.repo.viewed == []
    assert api.repo.evaluations == []
    assert [row["id"] for row in api.get("/candidates").json()["items"]] == (
        ["cand-mine", "cand-theirs"] if staff_id == "staff-1" else ["cand-mine"]
    )
    assert api.get("/candidates/does-not-exist?context=job-orders").status_code == 404


@pytest.mark.parametrize("staff_id", ["staff-2", None])
def test_staff_can_read_profiles_before_matching_without_a_job_order_grant(api, staff_id):
    api.sign_in_as("staff", "staff-1")
    record = api.repo.get("cand-theirs")
    record.assigned_staff_id = staff_id
    response = api.get("/candidates/cand-theirs")
    assert response.status_code == 200
    assert response.json()["profile"]["full_name"] == "Their Candidate"
    assert record.assigned_staff_id == staff_id
    assert api.repo.viewed == []
    assert api.repo.evaluations == []


def test_job_order_profile_does_not_require_the_candidates_page(api):
    api.sign_in_as("staff", "staff-1", pages=["job-orders"])
    assert api.get("/candidates/cand-theirs?context=job-orders").status_code == 200
    assert api.get("/candidates/cand-mine").status_code == 404
    assert api.get("/candidates").status_code == 404


@pytest.mark.parametrize("suffix", [
    "", "/resume", "/identity", "/whatsapp-chat", "/identity/passport/rec-2/file",
])
def test_job_order_read_context_requires_the_job_orders_grant(api, suffix):
    api.sign_in_as("staff", "staff-1")
    # Even an owned candidate cannot use a page permission they do not hold.
    assert api.get(f"/candidates/cand-mine{suffix}?context=job-orders").status_code == 404


@pytest.mark.parametrize("query", ["", "?context=job-orders"])
def test_profile_read_access_does_not_grant_writes_to_another_queue(api, query):
    api.sign_in_as("staff", "staff-1", pages=["candidates", "job-orders"])
    path = "/candidates/cand-theirs"
    assert api.put(f"{path}{query}", json={
        "is_resume": False, "confidence": 0, "full_name": "Not allowed",
    }).status_code == 404
    assert api.post(f"{path}/view{query}").status_code == 404
    assert api.post(f"{path}/evaluate{query}", json={
        "status": "shortlisted", "score": 4, "notes": "Not allowed",
    }).status_code == 404
    assert api.post(f"{path}/submit{query}", json={
        "target_type": "company", "target_name": "Example", "job_order_id": "JO-1",
    }).status_code == 404
    assert api.repo.get("cand-theirs").profile.full_name == "Their Candidate"
    assert api.repo.viewed == []
    assert api.repo.evaluations == []


def test_job_order_viewer_can_read_resume_and_passport_but_not_aadhaar_scan(api):
    from app.services.identity_files import IdentityFile

    api.sign_in_as("staff", "staff-1", pages=["job-orders"])
    path = "/candidates/cand-theirs"
    with patch("app.api.routes.get_storage_backend") as backend:
        backend.return_value.load.return_value = b"resume bytes"
        response = api.get(f"{path}/resume?context=job-orders")
        assert response.status_code == 200
        assert response.content == b"resume bytes"

    doc = {"_id": "passport-2", "document_type": "passport", "candidate_id": "cand-theirs"}
    with patch("app.db.identity_records.find_one", return_value=doc) as find, patch(
        "app.services.identity_files.load",
        return_value=IdentityFile(b"passport bytes", "application/pdf", "passport.pdf"),
    ):
        response = api.get(f"{path}/identity/passport/passport-2/file?context=job-orders")
        assert response.status_code == 200
        assert response.content == b"passport bytes"
        find.assert_called_once_with("cand-theirs", "passport", "passport-2")
        assert api.get(f"{path}/identity/aadhaar/rec-1/file?context=job-orders").status_code == 403


def test_job_order_identity_read_preserves_number_masking(api):
    api.sign_in_as("staff", "staff-1", pages=["job-orders"])
    with patch("app.db.identity_records.find_for_candidate", _fake_identity):
        response = api.get("/candidates/cand-theirs/identity?context=job-orders")
    assert response.status_code == 200
    card = response.json()["aadhaar"][0]
    assert card["masked_aadhaar_number"] == "XXXXXXXX9017"
    assert "aadhaar_number" not in card
    assert "raw" not in card
    assert "vid" not in card


def test_job_order_viewer_can_read_another_candidates_whatsapp_chat(api):
    api.sign_in_as("staff", "staff-1", pages=["job-orders"])
    record = api.repo.get("cand-theirs")
    record.source = "whatsapp"
    record.idempotency_key = "whatsapp/line-1/919876543210"
    with patch("app.api.routes.fetch_candidate_chat", return_value={"sessions": []}) as fetch:
        response = api.get("/candidates/cand-theirs/whatsapp-chat?context=job-orders")
    assert response.status_code == 200
    assert response.json()["available"] is True
    fetch.assert_called_once_with("919876543210")


def test_candidate_whatsapp_chat_is_proxied_for_the_owner(api):
    api.sign_in_as("staff", "staff-1")
    record = api.repo.get("cand-mine")
    record.source = "whatsapp"
    record.idempotency_key = "whatsapp/line-1/919876543210"
    transcript = {
        "wa_id": "919876543210",
        "sessions": [{"turns": [{"direction": "inbound", "text": "Hello"}]}],
    }

    with patch("app.api.routes.fetch_candidate_chat", return_value=transcript) as fetch:
        response = api.get("/candidates/cand-mine/whatsapp-chat")

    assert response.status_code == 200
    assert response.json()["available"] is True
    assert response.json()["sessions"][0]["turns"][0]["text"] == "Hello"
    fetch.assert_called_once_with("919876543210")


def test_candidate_whatsapp_chat_requires_profile_page_access(api):
    api.sign_in_as("staff", "staff-1", pages=["settings"])
    with patch("app.api.routes.fetch_candidate_chat") as fetch:
        response = api.get("/candidates/cand-theirs/whatsapp-chat")
    assert response.status_code == 404
    fetch.assert_not_called()


def test_staff_gets_404_for_a_missing_candidate(api):
    api.sign_in_as("staff", "staff-1")
    assert api.get("/candidates/does-not-exist").status_code == 404


def test_staff_can_edit_their_own_candidate_with_optional_details(api):
    api.sign_in_as("staff", "staff-1")

    response = api.put(
        "/candidates/cand-mine",
        json={"is_resume": False, "confidence": 0, "full_name": "Updated by owner"},
    )

    assert response.status_code == 200
    assert response.json()["profile"]["full_name"] == "Updated by owner"
    assert response.json()["profile"]["email"] is None
    assert response.json()["profile"]["phone"] is None


def test_staff_cannot_edit_someone_elses_candidate(api):
    api.sign_in_as("staff", "staff-1")

    response = api.put(
        "/candidates/cand-theirs",
        json={"is_resume": False, "confidence": 0, "full_name": "Not allowed"},
    )

    assert response.status_code == 404
    assert api.repo.get("cand-theirs").profile.full_name == "Their Candidate"


def test_staff_can_download_a_shared_profile_resume_before_matching(api):
    api.sign_in_as("staff", "staff-1")
    with patch("app.api.routes.get_storage_backend") as backend:
        backend.return_value.load.return_value = b"resume bytes"
        response = api.get("/candidates/cand-theirs/resume")
    assert response.status_code == 200
    assert response.content == b"resume bytes"


# --------------------------------------------------------------------------- #
#  Identity documents
#
#  The profile screen tells a recruiter that the Aadhaar number is masked and
#  that only an administrator is served the full one. That is a promise made in
#  the browser and kept by the server, so it is checked here rather than taken
#  on trust.
# --------------------------------------------------------------------------- #
def _fake_identity(_candidate_id=None):
    from datetime import datetime, timezone

    return {
        "aadhaar": [
            {
                "_id": "rec-1",
                "name": "Mine Candidate",
                "aadhaar_number": "123412349017",
                "masked_aadhaar_number": "XXXXXXXX9017",
                "aadhaar_number_valid": True,
                "vid": "9876543210987654",
                "address": "Vill Chaturbuhjwa, West Champaran, Bihar",
                # The unmasked number lives in here a dozen times over.
                "raw": {"aadhaar": {"aadhaar_number": "123412349017"}},
                "updated_at": datetime(2026, 8, 13, 9, 30, tzinfo=timezone.utc),
                "source": {"filename": "application.pdf", "pages": [54]},
            }
        ],
        "passport": [
            {
                "_id": "rec-2",
                "passport_number": "Z1234567",
                "surname": "Shah",
                "given_names": "Nasim",
                "expiry_date": "2031-03-14",
                "check_digits_valid": True,
                "raw_mrz": "P<INDSHAH<<NASIM<<<<<<<<<<<<<<<<<<<<<<<<<<<<",
                "raw": {"mrz": {"passport_number": "Z1234567"}},
                "updated_at": datetime(2026, 8, 13, 9, 31, tzinfo=timezone.utc),
                "source": {"filename": "application.pdf", "pages": [55]},
            }
        ],
    }


@pytest.mark.parametrize("candidate_id", ["cand-mine", "cand-theirs"])
def test_a_recruiter_is_served_the_masked_aadhaar_only(api, candidate_id):
    api.sign_in_as("staff", "staff-1")
    with patch("app.db.identity_records.find_for_candidate", _fake_identity):
        body = api.get(f"/candidates/{candidate_id}/identity").json()

    card = body["aadhaar"][0]
    assert card["masked_aadhaar_number"] == "XXXXXXXX9017"
    # The three places the full number could otherwise reach a browser.
    assert "aadhaar_number" not in card
    assert "vid" not in card
    assert "raw" not in card
    assert "raw_mrz" not in body["passport"][0]
    assert "raw" not in body["passport"][0]
    # What is left is still enough to recognise the document and find the page
    # it was read off.
    assert card["aadhaar_number_valid"] is True
    assert card["source"]["pages"] == [54]


def test_an_administrator_is_served_the_full_number(api):
    api.sign_in_as("admin", "admin-1")
    with patch("app.db.identity_records.find_for_candidate", _fake_identity):
        body = api.get("/candidates/cand-mine/identity").json()

    assert body["aadhaar"][0]["aadhaar_number"] == "123412349017"
    assert body["passport"][0]["passport_number"] == "Z1234567"
    # Never the whole OCR payload, whoever is asking — it carries the number in
    # a dozen places nobody is projecting or masking.
    assert "raw" not in body["aadhaar"][0]


def test_identity_documents_require_profile_page_access(api):
    api.sign_in_as("staff", "staff-1", pages=["settings"])
    with patch("app.db.identity_records.find_for_candidate", _fake_identity):
        assert api.get("/candidates/cand-theirs/identity").status_code == 404


# --------------------------------------------------------------------------- #
#  Pages the account was not granted
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/staff"),
        ("get", "/staff/workload"),
        ("get", "/job-orders/candidate-pool"),
        ("post", "/staff"),
        ("delete", "/staff/someone"),
        ("post", "/candidates/rebalance"),
        ("post", "/candidates/cand-mine/assign"),
        ("get", "/sla/alerts"),
        ("get", "/sla/breaches"),
        ("post", "/sla/scan"),
    ],
)
def test_ungranted_pages_are_indistinguishable_from_missing_routes(api, method, path):
    api.sign_in_as("staff", "staff-1")
    # Only POST carries a body; the client rejects `json=` on GET and DELETE.
    kwargs = {"json": {}} if method == "post" else {}
    response = getattr(api, method)(path, **kwargs)
    assert response.status_code == 404, (
        f"{method.upper()} {path} answered {response.status_code}, not 404"
    )


def test_a_granted_page_is_recognised_and_an_ungranted_page_is_not():
    staff = {"role": "staff", "pages": ["candidates", "job-orders", "settings"]}
    assert _has_page(staff, "job-orders") is True
    assert _has_page(staff, "sourcing") is False


def test_an_admin_reaches_every_page_even_with_an_old_session_shape():
    assert _has_page({"role": "admin"}, "users") is True


def test_reallocation_is_independent_of_staff_directory_access():
    manager_with_directory = {"role": "manager", "pages": ["staff"], "actions": []}
    granted_staff = {
        "role": "staff",
        "pages": ["candidates"],
        "actions": ["reallocate-candidates"],
    }

    assert _has_page(manager_with_directory, "staff") is True
    assert _has_action(manager_with_directory, "reallocate-candidates") is False
    assert _has_action(granted_staff, "reallocate-candidates") is True
    assert _has_action({"role": "admin"}, "reallocate-candidates") is True


def test_staff_directory_access_alone_cannot_call_reallocation_api(api):
    api.sign_in_as("manager", "manager-1", pages=["candidates", "staff"], actions=[])
    response = api.post("/candidates/cand-mine/assign", json={"staff_id": "staff-2"})
    assert response.status_code == 404


# --------------------------------------------------------------------------- #
#  Evaluation
# --------------------------------------------------------------------------- #
def test_marking_viewed_is_scoped_to_the_caller(api):
    """The staff id has to reach the repository, or the query would stamp a
    profile belonging to someone else."""
    api.sign_in_as("staff", "staff-1")
    assert api.post("/candidates/cand-mine/view").status_code == 200
    assert api.repo.viewed == [("cand-mine", "staff-1")]


def test_admin_marking_viewed_is_not_scoped(api):
    api.sign_in_as("admin", "admin-1")
    api.post("/candidates/cand-mine/view")
    assert api.repo.viewed == [("cand-mine", None)]


def test_staff_cannot_unverify_a_candidate(api):
    api.sign_in_as("staff", "staff-1")
    api.repo.get("cand-mine").status = "verified"
    response = api.post("/candidates/cand-mine/unverify")
    assert response.status_code == 403
    assert api.repo.get("cand-mine").status == "verified"


def test_staff_cannot_evaluate_someone_elses_candidate(api):
    api.sign_in_as("staff", "staff-1")
    response = api.post("/candidates/cand-theirs/evaluate", json={"status": "shortlisted", "score": 4})
    assert response.status_code == 404
    assert api.repo.evaluations == []


def test_evaluation_records_status_score_and_notes(api):
    api.sign_in_as("staff", "staff-1")
    response = api.post(
        "/candidates/cand-mine/evaluate",
        json={"status": "shortlisted", "score": 4, "notes": "Strong fabrication background."},
    )
    assert response.status_code == 200
    assert api.repo.evaluations == [
        ("cand-mine", "staff-1", "shortlisted", 4, "Strong fabrication background.")
    ]


def test_evaluation_requires_non_empty_staff_remarks(api):
    api.sign_in_as("staff", "staff-1")
    for notes in (None, "", "   "):
        response = api.post(
            "/candidates/cand-mine/evaluate",
            json={"status": "shortlisted", "score": 4, "notes": notes},
        )
        assert response.status_code == 422
        assert response.json()["detail"] == (
            "Staff remarks are required before reviewing a candidate."
        )
    assert api.repo.evaluations == []


def test_evaluation_trims_staff_remarks(api):
    api.sign_in_as("staff", "staff-1")
    response = api.post(
        "/candidates/cand-mine/evaluate",
        json={"status": "shortlisted", "notes": "  Strong communicator.  "},
    )
    assert response.status_code == 200
    assert api.repo.evaluations[-1][-1] == "Strong communicator."


def test_unknown_evaluation_status_is_rejected(api):
    api.sign_in_as("staff", "staff-1")
    response = api.post("/candidates/cand-mine/evaluate", json={"status": "maybe-ish"})
    assert response.status_code == 400
    assert api.repo.evaluations == []


@pytest.mark.parametrize("score", [0, 6, -1])
def test_score_outside_one_to_five_is_rejected(api, score):
    api.sign_in_as("staff", "staff-1")
    response = api.post("/candidates/cand-mine/evaluate", json={"status": "shortlisted", "score": score})
    assert response.status_code == 422


# --------------------------------------------------------------------------- #
#  Demo accounts
# --------------------------------------------------------------------------- #
def test_demo_endpoint_offers_only_the_super_admin(api, monkeypatch):
    """With demo mode on, the login screen advertises one way in: the admin
    dashboard.

    The staff account still exists and still signs in — see the seeding tests
    below — it is just not published to anyone who loads the login page.
    """
    from app.api import routes

    monkeypatch.setattr(routes.settings, "demo_accounts_enabled", True)
    monkeypatch.setattr(routes.settings, "admin_password", "demo-pw")
    body = api.get("/auth/demo-accounts").json()
    assert body["enabled"] is True
    by_role = {a["role"]: a for a in body["accounts"]}
    assert set(by_role) == {"admin"}
    from app.config import settings
    assert by_role["admin"]["email"] == settings.admin_email
    # A button that fills a blank password would fail the sign-in it triggers.
    assert all(a["password"] for a in body["accounts"])


def test_demo_endpoint_goes_quiet_when_demo_mode_is_off(api, monkeypatch):
    """Turning demo mode off must stop the credentials being published — the
    endpoint is unauthenticated, and one of the two accounts is an admin."""
    from app.api import routes

    monkeypatch.setattr(routes.settings, "demo_accounts_enabled", False)
    body = api.get("/auth/demo-accounts").json()
    assert body == {"enabled": False, "accounts": []}


def test_demo_seeding_creates_only_the_admin_account():
    """Startup must not recreate a staff member an admin removed."""
    from app.db.users import ADMIN_ROLE, ensure_demo_accounts

    created_docs = []

    class FakeRepo:
        def find_by_email(self, email):
            return next((d for d in created_docs if d["email"] == email), None)

        def create(self, email, password, name, role, **_kwargs):
            created_docs.append({"email": email, "role": role, "name": name})
            return None

    with patch("app.db.users.UserRepository", FakeRepo):
        created = ensure_demo_accounts("a@x.com", "pw1")

    assert created == ["a@x.com"]
    assert [d["role"] for d in created_docs] == [ADMIN_ROLE]


def test_demo_seeding_never_resets_an_existing_account():
    """An operator who changes the demo password keeps that change across
    restarts — seeding creates, it does not overwrite."""
    from app.db.users import ensure_demo_accounts

    class FakeRepo:
        def find_by_email(self, email):
            return {"email": email}  # everything already exists

        def create(self, **_kwargs):  # pragma: no cover - must never run
            raise AssertionError("seeding overwrote an existing account")

    with patch("app.db.users.UserRepository", FakeRepo):
        assert ensure_demo_accounts("a@x.com", "pw1") == []


def test_legacy_staff_reviewer_is_removed_but_a_real_account_is_not():
    from app.db.users import remove_legacy_demo_staff

    deleted = []

    class LegacyRepo:
        def find_by_email(self, email):
            assert email == "staff@gmail.com"
            return {"_id": "legacy-staff", "email": email, "role": "staff", "name": "Staff Reviewer"}

        def delete_staff(self, staff_id):
            deleted.append(staff_id)
            return True

    with patch("app.db.users.UserRepository", LegacyRepo):
        assert remove_legacy_demo_staff() == "legacy-staff"
    assert deleted == ["legacy-staff"]

    class RealRepo(LegacyRepo):
        def find_by_email(self, email):
            return {"_id": "real-staff", "email": email, "role": "staff", "name": "Priya"}

        def delete_staff(self, staff_id):  # pragma: no cover - must stay untouched
            raise AssertionError("real staff account was deleted")

    with patch("app.db.users.UserRepository", RealRepo):
        assert remove_legacy_demo_staff() is None


# --------------------------------------------------------------------------- #
#  Evaluation statuses
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", ["shortlisted", "interviewing", "rejected"])
def test_the_three_statuses_the_evaluator_offers_are_accepted(api, status):
    api.sign_in_as("staff", "staff-1")
    response = api.post(
        "/candidates/cand-mine/evaluate",
        json={"status": status, "score": 3, "notes": "Reviewed by staff."},
    )
    assert response.status_code == 200, f"{status} was rejected by the API"


# --------------------------------------------------------------------------- #
#  WebSocket auth
# --------------------------------------------------------------------------- #
def test_websocket_refuses_a_connection_with_no_token(api):
    """The socket must be rejected before accept(), so an unauthenticated client
    never reaches a state where it could be sent an event."""
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with api.websocket_connect("/ws?token=") as socket:
            socket.receive_text()
    assert excinfo.value.code == 4401


def test_websocket_refuses_a_forged_token(api):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with api.websocket_connect("/ws?token=not.a.real.token") as socket:
            socket.receive_text()
