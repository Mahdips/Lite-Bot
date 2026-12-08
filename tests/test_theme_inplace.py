"""Theme toggle stays on the current section + dark-mode readability guards."""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest

import bot


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "theme2.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    from fastapi.testclient import TestClient

    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return c


def test_toggle_returns_to_the_same_section(client):
    response = client.get("/admin/toggle-theme?section=/admin?section=home", follow_redirects=False)
    assert response.headers["location"] == "/admin?section=home"
    assert "lite_theme=dark" in response.headers.get("set-cookie", "")


def test_toggle_switch_link_carries_the_section(client):
    html = client.get("/admin?section=products").text
    assert "/admin/toggle-theme?section=/admin?section=products" in html


def test_toggle_ignores_off_site_targets(client):
    response = client.get("/admin/toggle-theme?section=https://evil.example", follow_redirects=False)
    assert response.headers["location"] == "/admin"


def test_dark_mode_neutralizes_default_button_colors():
    source = open(bot.__file__, encoding="utf-8").read()
    # buttons must not fall back to the browser's black-on-light defaults
    assert "button{font-family:inherit;color:var(--text)" in source
    assert "body.dark .avatar{background:var(--line-2)" in source


def test_every_theme_toggle_render_matches_the_current_theme(client):
    client.get("/admin/toggle-theme?to=dark", follow_redirects=False)
    dark_home = client.get("/admin?section=home")
    assert 'class="dark"' in dark_home.text
    client.get("/admin/toggle-theme?to=light", follow_redirects=False)
    light_home = client.get("/admin?section=home")
    assert 'class="dark"' not in light_home.text
