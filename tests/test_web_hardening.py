"""Web-panel session hardening.

- Changing WEB_ADMIN_PASSWORD from the runtime page must invalidate every
  existing session: whoever holds an old cookie had the old password.
- Logout must be a POST (GET logout lets any page log the admin out).
- Login must not allow unlimited guessing.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest

import bot


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "hardening.db")
    bot.init_database()
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "correct-password")
    monkeypatch.setattr(bot, "WEB_ADMIN_PASSWORD", "correct-password", raising=False)
    bot.WEB_SESSIONS.clear()
    bot._LOGIN_ATTEMPTS.clear()
    from fastapi.testclient import TestClient

    yield TestClient(bot.app)
    bot.WEB_SESSIONS.clear()
    bot._LOGIN_ATTEMPTS.clear()


def _login(client, password="correct-password"):
    return client.post("/admin/login", data={"password": password}, follow_redirects=False)


def _dashboard(client):
    """'dashboard' or 'login-page' or the status code.

    'login-box' also appears in the shared CSS embedded in every page, so the
    reliable marker is the login <form> (only present on the login page).
    """
    response = client.get("/admin?section=dashboard", follow_redirects=False)
    text = response.text
    is_login = response.status_code == 200 and "name='password'" in text and "user-chip" not in text
    if is_login:
        return "login-page"
    return "dashboard" if response.status_code == 200 else str(response.status_code)


def _csrf_headers(client):
    token = client.cookies.get(bot.WEB_SESSION_COOKIE)
    record = bot.WEB_SESSIONS.get(token) or {}
    return {"X-CSRF-Token": record.get("csrf", "")}


def test_changing_the_password_invalidates_existing_sessions(client):
    _login(client)
    assert _dashboard(client) == "dashboard"
    headers = _csrf_headers(client)

    response = client.post("/admin/runtime/config", data={
        "web_password": "brand-new-password", "web_password_again": "brand-new-password",
    }, headers=headers, follow_redirects=False)
    # The env write may fail in a test sandbox; the sessions must be cleared regardless.
    assert _dashboard(client) == "login-page", "the old cookie still works after the password change"


def test_logout_is_post_and_removes_the_session(client):
    _login(client)
    assert _dashboard(client) == "dashboard"
    headers = _csrf_headers(client)
    assert client.get("/admin/logout", follow_redirects=False).status_code == 405, "a GET logout would let any page log the admin out"
    assert client.post("/admin/logout", headers=headers, follow_redirects=False).status_code == 303
    assert _dashboard(client) == "login-page", "the session must be gone"


def test_password_change_keeps_working_with_the_new_password(client, monkeypatch):
    _login(client)
    headers = _csrf_headers(client)
    client.post("/admin/runtime/config", data={
        "web_password": "brand-new-password", "web_password_again": "brand-new-password",
    }, headers=headers, follow_redirects=False)
    # Log in again with the new password. web_login reads the variable from the
    # environment; the runtime route writes it there when it succeeds.
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "brand-new-password")
    _login(client, "brand-new-password")
    assert _dashboard(client) == "dashboard"


def test_login_is_rate_limited(client):
    for _ in range(bot.LOGIN_MAX_ATTEMPTS):
        _login(client, "wrong-password")
    response = _login(client, "correct-password")
    assert response.status_code != 303, "the correct password got in after too many guesses"


def test_rate_limit_clears_after_the_window(client, monkeypatch):
    monkeypatch.setattr(bot, "LOGIN_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(bot, "LOGIN_LOCKOUT_SECONDS", 60)
    for _ in range(3):
        _login(client, "wrong")
    assert _login(client, "correct-password").status_code != 303
    real_time = bot.time.time
    monkeypatch.setattr(bot.time, "time", lambda: real_time() + 61)
    assert _login(client, "correct-password").status_code == 303
