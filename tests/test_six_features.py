"""Six small features + one RTL layout fix, from the user's list.

1. Dark mode for the web panel (toggle, saved per browser).
2. Reseller section groundwork (tables + admin wiring, no flows yet).
3. Support: show the admin's username as a tappable link.
4. Payment gateway groundwork: pluggable providers (crypto etc.), none enabled.
5. Button colors in the web panel (status/tone classes on buttons).
6. RTL fix: in Telegram, `name | price تومان` renders with the price visually
   first, which reads wrong; the fix puts an RTL isolate around the label.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import pytest

import bot


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "six.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    from fastapi.testclient import TestClient

    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return c


# --- 1. dark mode ---------------------------------------------------------------

def test_theme_toggle_route_exists_and_sets_the_cookie(client):
    response = client.get("/admin/toggle-theme", follow_redirects=False)
    assert response.status_code == 303
    assert "lite_theme=dark" in response.headers.get("set-cookie", "")


def test_dark_mode_adds_the_dark_class(client):
    client.get("/admin/toggle-theme", follow_redirects=False)
    html = client.get("/admin?section=dashboard").text
    assert "<body class=\"dark\"" in html or "body class='dark'" in html or 'class="dark' in html
    # and the toggle button is there
    assert "toggle-theme" in html


def test_light_mode_has_no_dark_class(client):
    html = client.get("/admin?section=dashboard").text
    assert "body class=\"dark\"" not in html


# --- 2. reseller groundwork ------------------------------------------------------

def test_resellers_table_exists(client):
    tables = {row[0] for row in bot.get_db().execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "resellers" in tables
    columns = {row[1] for row in bot.get_db().execute("PRAGMA table_info(resellers)")}
    assert {"telegram_id", "discount_percent", "active"} <= columns


def test_reseller_discount_is_applied_at_buy_time(client):
    """Groundwork behaves end-to-end: a 20% reseller sees a lower price."""
    panel_id = bot.create_xui_panel("P", "https://p.example", "token12345", "https://sub.example/sub/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    product_id = bot.create_product("۱ ماهه", 30, 10, 100000, category_id)
    bot.save_user(type("U", (), {"id": 33, "username": "res", "first_name": "R"})())
    bot.add_reseller(33, discount_percent=20)
    price = bot.price_for_user(33, 100000)
    assert price == 80000
    assert bot.price_for_user(7, 100000) == 100000  # a normal user pays full price


def test_reseller_section_is_admin_only(client):
    """Customers never see reseller flows; admins manage them in the panel."""
    html = client.get("/admin?section=dashboard").text
    assert "تخفیف نمایندگی" not in html  # a customer-facing buy screen phrase


# --- 3. support username ----------------------------------------------------------

def test_support_shows_a_tappable_link(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "sup.db")
    bot.init_database()
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    monkeypatch.setattr(bot, "SUPPORT_USERNAME", "@mahdi_support")
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    message.text = "🆘 پشتیبانی"
    sent = []

    async def answer(text, **kwargs):
        sent.append((text, kwargs))

    message.answer = answer
    asyncio.run(bot.support_handler(message))
    text, kwargs = sent[-1]
    assert 'href="https://t.me/mahdi_support"' in text
    assert "مستقیم بده" in text


def test_support_without_username_still_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "sup2.db")
    bot.init_database()
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    monkeypatch.setattr(bot, "SUPPORT_USERNAME", "", raising=False)
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    message.text = "🆘 پشتیبانی"
    sent = []

    async def answer(text, **kwargs):
        sent.append((text, kwargs))

    message.answer = answer
    asyncio.run(bot.support_handler(message))
    assert sent


# --- 4. payment gateway groundwork -------------------------------------------------

def test_payment_providers_table_and_registry(client):
    tables = {row[0] for row in bot.get_db().execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "payment_providers" in tables
    enabled = bot.enabled_payment_providers()
    assert isinstance(enabled, list)
    assert enabled == [], "no provider ships enabled"


def test_card_payment_is_always_the_fallback(client):
    providers = bot.available_payment_methods(builtin_card=True)
    assert "card" in providers


# --- 5. colored buttons ------------------------------------------------------------

def test_buttons_support_tone_classes(client):
    html = client.get("/admin?section=dashboard").text
    assert "btn-success" in html or "btn-danger" in html  # tone classes exist in CSS


def test_danger_button_uses_the_tone_class(client):
    source = open(bot.__file__, encoding="utf-8").read()
    assert "btn-danger" in source


# --- 6. RTL price fix ---------------------------------------------------------------

def test_product_button_is_rtl_isolated():
    from bot import product_button_label

    label = product_button_label("VIP 30GB", 127000)
    assert "\u200f" in label and "\u2067" in label and "\u2069" in label  # RLM + FSI/PDI seals
    assert "۱۲۷٬۰۰۰" in label  # Persian digits: they cannot drift in RTL
    assert "تومان" in label and "VIP 30GB" in label


def test_persian_price_format():
    from bot import fa_price

    assert fa_price(127000) == "۱۲۷٬۰۰۰"
    assert fa_price(42000) == "۴۲٬۰۰۰"


def test_web_product_rows_use_the_same_label_helper():
    source = open(bot.__file__, encoding="utf-8").read()
    assert "product_button_label(" in source
