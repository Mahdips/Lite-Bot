"""Admin-panel values must be HTML-escaped (stored and reflected XSS).

jinja2.Template() does not autoescape. Telegram users control first_name and
username (saved on /start), admins control panel/category/product names, and
`flash` comes straight from the query string. All of them were rendered raw,
so a Telegram user could run script in the admin's browser by opening the
users page.
"""

import os
import urllib.parse

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest

import bot

PAYLOAD = "<script>alert(1)</script>"
ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "xss.db")
    bot.init_database()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    from fastapi.testclient import TestClient

    client = TestClient(bot.app)
    client.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return client


def _seed_evil_rows():
    user = type("U", (), {"id": 4242, "username": "evil", "first_name": PAYLOAD, "last_name": None})()
    bot.save_user(user)
    panel_id = bot.create_xui_panel(PAYLOAD, "https://p.example", "token12345", "https://s.example/sub/{sub_id}")
    category_id = bot.create_category(PAYLOAD, panel_id, [1])
    product_id = bot.create_product(PAYLOAD, 30, 10, 1000, category_id)
    return panel_id, category_id, product_id


@pytest.mark.parametrize("url", [
    "/admin?section=users",
    "/admin?section=panels",
    "/admin?section=products",
    "/admin/user/{user}",
    "/admin/panel/{panel}",
    "/admin/panel/{panel}/edit",
    "/admin/category/{category}/edit",
    "/admin/product/{product}/edit",
])
def test_stored_values_are_escaped(admin, url):
    panel_id, category_id, product_id = _seed_evil_rows()
    response = admin.get(url.format(user=4242, panel=panel_id, category=category_id, product=product_id))
    assert response.status_code == 200, (url, response.status_code)
    assert PAYLOAD not in response.text, f"{url}: a stored value is rendered unescaped"
    assert ESCAPED in response.text, f"{url}: the value is missing instead of escaped"


def test_flash_from_the_query_string_is_escaped(admin):
    response = admin.get("/admin?section=home&flash=" + urllib.parse.quote("<img src=x onerror=alert(2)>"))
    assert "<img src=x onerror=alert(2)>" not in response.text
    assert "&lt;img src=x onerror=alert(2)&gt;" in response.text


def test_login_page_error_is_escaped(admin):
    response = admin.get("/admin?section=home&flash=" + urllib.parse.quote(PAYLOAD))
    assert PAYLOAD not in response.text


def test_section_titles_cannot_inject(admin):
    response = admin.get("/admin?section=" + urllib.parse.quote(PAYLOAD))
    assert response.status_code == 200 and PAYLOAD not in response.text
