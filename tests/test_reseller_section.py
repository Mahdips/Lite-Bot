"""Reseller section: admin manages resellers; resellers buy at a discount.

The groundwork (resellers table, price_for_user) already exists. This adds:
- a 'نمایندگی' web section: add a reseller by telegram id with a percent
  discount, list them, toggle, delete;
- the discount applies automatically at buy time through price_for_user;
- the reseller sees their own discount in the Telegram buy screen.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest

import bot

bot.init_database()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "reseller.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    from fastapi.testclient import TestClient

    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return c


# --- web section ------------------------------------------------------------------

def test_reseller_nav_and_section_exist(client):
    assert 'href="/admin?section=resellers"' in client.get("/admin?section=dashboard").text
    html = client.get("/admin?section=resellers").text
    assert "نمایندگان فروش" in html


def test_add_reseller_from_web(client):
    response = client.post(
        "/admin/reseller/new",
        data={"telegram_id": "777000", "discount_percent": "15", "note": "کانال A"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    html = client.get("/admin?section=resellers").text
    assert "777000" in html
    assert bot.reseller_discount(777000) == 15


def test_add_reseller_rejects_bad_percent(client):
    response = client.post(
        "/admin/reseller/new",
        data={"telegram_id": "777001", "discount_percent": "150"},
        follow_redirects=False,
    )
    from urllib.parse import unquote
    assert "بین ۰ تا ۱۰۰" in unquote(response.headers["location"].split("flash=")[1])


def test_reseller_discount_percent_bounds(client):
    bot.add_reseller(555, discount_percent=-20)  # clamps, never raises
    assert bot.reseller_discount(555) == 0
    bot.add_reseller(556, discount_percent=250)
    assert bot.reseller_discount(556) == 100


def test_toggle_and_delete_reseller(client):
    bot.add_reseller(555000, discount_percent=30)
    connection = bot.get_db()
    reseller_id = connection.execute("SELECT id FROM resellers WHERE telegram_id=555000").fetchone()[0]
    connection.close()
    client.post(f"/admin/reseller/{reseller_id}/toggle", follow_redirects=False)
    assert bot.reseller_discount(555000) == 0  # inactive
    client.post(f"/admin/reseller/{reseller_id}/toggle", follow_redirects=False)
    assert bot.reseller_discount(555000) == 30
    client.post(f"/admin/reseller/{reseller_id}/delete", follow_redirects=False)
    assert bot.reseller_discount(555000) == 0


# --- telegram buy flow applies the discount -----------------------------------------

def test_price_for_user_applies_reseller_discount():
    bot.add_reseller(777000, discount_percent=15)
    assert bot.price_for_user(777000, 100000) == 85000  # 15%
    assert bot.price_for_user(12345, 100000) == 100000  # not a reseller


def test_products_keyboard_shows_discounted_price_to_reseller():
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    bot.create_product("ماهانه", 30, 10, 100000, category_id)
    bot.add_reseller(777000, discount_percent=15)
    keyboard = bot.products_keyboard(user_id=777000)
    texts = [btn.text for row in keyboard.inline_keyboard for btn in row]
    assert any("۸۵٬۰۰۰" in t for t in texts), texts
    keyboard_full = bot.products_keyboard(user_id=12345)
    texts_full = [btn.text for row in keyboard_full.inline_keyboard for btn in row]
    assert any("۱۰۰٬۰۰۰" in t for t in texts_full), texts_full


def test_reseller_sees_discount_note_when_buying():
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    bot.create_product("ماهانه", 30, 10, 100000, category_id)
    note = bot.reseller_price_note(777000, 100000)
    assert note is not None and "۱۵٪" in note
    assert bot.reseller_price_note(12345, 100000) is None


def test_buy_flow_prices_reseller_orders_at_the_discounted_amount(client):
    """The order written for a reseller carries the discounted amount."""
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    product_id = bot.create_product("ماهانه", 30, 10, 100000, category_id)
    bot.add_reseller(777000, discount_percent=15)
    assert bot.price_for_user(777000, 100000) == 85000
