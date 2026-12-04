"""Sign-in hardening: login lockout, create-only admin seeding, safe defaults,
and the refusal to start on the built-in AUTH_SECRET."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import login_limit
from app.api import routes
from app.config import Settings


@pytest.fixture(autouse=True)
def _fresh_counts():
    login_limit.reset()
    yield
    login_limit.reset()


class StubUsers:
    """`users.authenticate` that accepts exactly one password."""

    def __init__(self, password: str = "right-pw"):
        self.password = password
        self.calls = 0

    def authenticate(self, email, password):
        self.calls += 1
        return object() if password == self.password else None


# --------------------------------------------------------------------------- #
#  Lockout
# --------------------------------------------------------------------------- #
def test_sixth_attempt_is_refused_even_with_the_right_password():
    users = StubUsers()
    for _ in range(login_limit.MAX_FAILURES):
        assert login_limit.authenticate(users, "ravi@x.com", "guess") is None

    with pytest.raises(HTTPException) as refused:
        login_limit.authenticate(users, "ravi@x.com", "right-pw")

    assert refused.value.status_code == 429
    assert "Try again in 15 minutes" in refused.value.detail
    assert int(refused.value.headers["Retry-After"]) > 14 * 60
    # The refused attempt never reached the password check.
    assert users.calls == login_limit.MAX_FAILURES


def test_a_correct_sign_in_clears_the_count():
    users = StubUsers()
    for _ in range(login_limit.MAX_FAILURES - 1):
        login_limit.authenticate(users, "ravi@x.com", "guess")
    assert login_limit.authenticate(users, "ravi@x.com", "right-pw") is not None

    # A fresh allowance: another four wrong guesses are not refused.
    for _ in range(login_limit.MAX_FAILURES - 1):
        assert login_limit.authenticate(users, "ravi@x.com", "guess") is None


def test_the_count_ignores_case_and_spaces_and_is_per_email():
    users = StubUsers()
    for _ in range(login_limit.MAX_FAILURES):
        login_limit.authenticate(users, " Ravi@X.com ", "guess")

    with pytest.raises(HTTPException):
        login_limit.authenticate(users, "ravi@x.com", "guess")
    # Somebody else's account is untouched.
    assert login_limit.authenticate(users, "arun@x.com", "right-pw") is not None


def test_web_login_returns_429_after_five_wrong_passwords():
    with patch("app.api.routes.users", StubUsers()):
        http = TestClient(routes.app)
        statuses = [
            http.post("/auth/login", json={"email": "a@x.com", "password": "guess"}).status_code
            for _ in range(login_limit.MAX_FAILURES + 1)
        ]
        refused = http.post("/auth/login", json={"email": "a@x.com", "password": "right-pw"})

    assert statuses == [401] * login_limit.MAX_FAILURES + [429]
    assert refused.status_code == 429
    assert "Retry-After" in refused.headers


def test_phone_login_shares_the_lockout():
    """The phone sign-in must not be a way around the web lockout."""
    with patch("app.api.routes.users", StubUsers()), patch("app.mobile_calls.users", StubUsers()):
        http = TestClient(routes.app)
        for _ in range(login_limit.MAX_FAILURES):
            http.post("/auth/login", json={"email": "a@x.com", "password": "guess"})
        phone = http.post(
            "/api/mobile/login",
            json={"email": "a@x.com", "password": "right-pw", "device_id": "dev-1"},
        )

    assert phone.status_code == 429


# --------------------------------------------------------------------------- #
#  Admin seeding
# --------------------------------------------------------------------------- #
class FakeRepo:
    def __init__(self, existing=()):
        self.docs = {email: {"email": email} for email in existing}
        self.created = []

    def find_by_email(self, email):
        return self.docs.get(email)

    def create(self, email, password, name, role, **_kwargs):
        self.created.append((email, role))

    def set_password(self, *_args):  # pragma: no cover - must never run
        raise AssertionError("seeding reset an existing account's password")


def test_seeding_never_resets_an_existing_admin_password():
    from app.db.users import ensure_seed_user

    repo = FakeRepo(existing=["admin@x.com"])
    with patch("app.db.users.UserRepository", lambda: repo):
        ensure_seed_user("admin@x.com", "configured-pw")
    assert repo.created == []


def test_seeding_creates_the_first_admin_only_when_a_password_is_set():
    from app.db.users import ensure_seed_user

    repo = FakeRepo()
    with patch("app.db.users.UserRepository", lambda: repo):
        ensure_seed_user("admin@x.com", "")
        assert repo.created == []
        ensure_seed_user("admin@x.com", "configured-pw")
    assert repo.created == [("admin@x.com", "admin")]


# --------------------------------------------------------------------------- #
#  Defaults and the startup check
# --------------------------------------------------------------------------- #
def test_defaults_publish_no_password():
    fields = Settings.model_fields
    assert fields["demo_accounts_enabled"].default is False
    assert fields["admin_password"].default == ""
    assert fields["demo_admin_password"].default == ""


def test_startup_refuses_the_built_in_auth_secret(monkeypatch):
    monkeypatch.setattr(routes, "_under_test", lambda: False)

    monkeypatch.setattr(routes.settings, "auth_secret", Settings.model_fields["auth_secret"].default)
    with pytest.raises(RuntimeError, match="AUTH_SECRET"):
        routes._require_auth_secret()

    monkeypatch.setattr(routes.settings, "auth_secret", "")
    with pytest.raises(RuntimeError, match="AUTH_SECRET"):
        routes._require_auth_secret()

    monkeypatch.setattr(routes.settings, "auth_secret", "a-real-random-secret-value")
    routes._require_auth_secret()  # does not raise
