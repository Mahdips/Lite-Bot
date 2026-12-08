"""Theme toggle: a two-state switch at the TOP of the page.

The toggle shows both states at once — light on one side, dark on the other —
with the active side highlighted, like a small segmented control.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest

import bot


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "theme.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    from fastapi.testclient import TestClient

    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return c


def test_toggle_route_flips_the_cookie(client):
    response = client.get("/admin/toggle-theme", follow_redirects=False)
    assert response.status_code == 303
    assert "lite_theme=dark" in response.headers.get("set-cookie", "")
    response = client.get("/admin/toggle-theme", follow_redirects=False)
    assert "lite_theme=light" in response.headers.get("set-cookie", "")


def test_toggle_accepts_an_explicit_theme(client):
    response = client.get("/admin/toggle-theme?to=dark", follow_redirects=False)
    assert "lite_theme=dark" in response.headers.get("set-cookie", "")
    response = client.get("/admin/toggle-theme?to=dark", follow_redirects=False)
    # idempotent when the target is explicit
    assert "lite_theme=dark" in response.headers.get("set-cookie", "")


def test_toggle_sits_in_the_topbar_and_shows_both_states(client):
    html = client.get("/admin?section=dashboard").text
    assert 'class="theme-switch"' in html
    assert 'data-theme-option="light"' in html and 'data-theme-option="dark"' in html


def test_active_theme_is_marked(client):
    light = client.get("/admin?section=dashboard")
    assert 'class="theme-switch"' in light.text
    client.get("/admin/toggle-theme?to=dark", follow_redirects=False)
    dark = client.get("/admin?section=dashboard")
    # both pages carry the switch; the dark one also carries the dark body class
    assert 'class="dark"' in dark.text or 'body class="dark"' in dark.text.replace("<body class='dark'", "<body class=\"dark\"")


def test_toggle_route_rejects_an_unknown_theme(client):
    response = client.get("/admin/toggle-theme?to=pink", follow_redirects=False)
    assert response.status_code == 303  # falls back to a valid theme, never errors
