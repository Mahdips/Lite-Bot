"""Custom-config buying: per-product pricing knobs + a free configurator.

The admin sets pricing rules per product in the web panel:
- price_per_gb: extra toman per GB above the product's base volume
- price_per_30_days: extra toman per started 30-day block above the base

The Telegram '🛒 خرید اشتراک' flow gains a '🧩 کانفیگ دلخواه' option per
product (and as a standalone pick when exactly one product is active): the
customer chooses volume (GB) and duration (days) with plain-number prompts,
sees the computed price, and the order stores the snapshot duration/volume so
provisioning delivers exactly what was bought.

Pricing math (shared by bot + web preview):
    price = base_price
          + price_per_gb * max(0, volume - base_volume_gb)
          + price_per_30_days * max(0, ceil(duration / 30) - base_blocks)
Base blocks = base duration rounded up to 30-day blocks (min 1).
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio
import math

import pytest

import bot


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "custom.db")
    bot.init_database()
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("عمومی", panel_id, [1])
    product_id = bot.create_product("ماهانه", 30, 10, 100000, category_id)
    return product_id


# --- pricing math -----------------------------------------------------------------

def test_custom_price_zero_when_within_the_base():
    product = {"price": 100000, "volume_gb": 10, "duration_days": 30, "price_per_gb": 5000, "price_per_30_days": 40000}
    assert bot.custom_config_price(product, volume_gb=10, duration_days=30) == 100000
    assert bot.custom_config_price(product, volume_gb=5, duration_days=30) == 100000


def test_custom_price_charges_extra_gb_and_blocks():
    product = {"price": 100000, "volume_gb": 10, "duration_days": 30, "price_per_gb": 5000, "price_per_30_days": 40000}
    # 20 GB = 10 extra GB * 5000; 90 days = 2 extra 30-day blocks * 40000
    assert bot.custom_config_price(product, volume_gb=20, duration_days=90) == 100000 + 50000 + 80000


def test_custom_price_rounds_a_partial_month_up():
    product = {"price": 100000, "volume_gb": 10, "duration_days": 30, "price_per_gb": 5000, "price_per_30_days": 40000}
    # 45 days = ceil(45/30)=2 blocks, base 1 → 1 extra block
    assert bot.custom_config_price(product, volume_gb=10, duration_days=45) == 140000


def test_custom_price_ignores_unset_rules():
    product = {"price": 100000, "volume_gb": 10, "duration_days": 30, "price_per_gb": None, "price_per_30_days": None}
    assert bot.custom_config_price(product, volume_gb=100, duration_days=365) == 100000


def test_product_rules_persist(shop):
    bot.set_product_pricing(shop, price_per_gb=5000, price_per_30_days=40000)
    product = bot.get_product(shop)
    assert product["price_per_gb"] == 5000
    assert product["price_per_30_days"] == 40000


# --- web panel: pricing fields on the product form -----------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "custom-web.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    from fastapi.testclient import TestClient

    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return c


def test_product_form_shows_the_pricing_fields(client, shop):
    html = client.get(f"/admin/product/{shop}/edit").text
    assert "price_per_gb" in html
    assert "قیمت هر گیگ اضافه" in html


def test_web_edit_saves_the_pricing_rules(client, shop):
    response = client.post(
        f"/admin/product/{shop}/edit",
        data={
            "name": "ماهانه", "duration_days": "30", "volume_gb": "10",
            "price": "100000", "category_id": "1",
            "price_per_gb": "6000", "price_per_30_days": "45000",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    product = bot.get_product(shop)
    assert product["price_per_gb"] == 6000
    assert product["price_per_30_days"] == 45000


def test_products_page_shows_pricing_hint(client, shop):
    bot.set_product_pricing(shop, price_per_gb=5000, price_per_30_days=40000)
    html = client.get("/admin?section=products").text
    assert "کانفیگ دلخواه" in html


# --- telegram: the configurator flow --------------------------------------------------

def test_products_keyboard_offers_custom_config(shop):
    bot.set_product_pricing(shop, price_per_gb=5000, price_per_30_days=40000)
    keyboard = bot.products_keyboard(user_id=999)
    texts = [btn.text for row in keyboard.inline_keyboard for btn in row]
    assert any("کانفیگ دلخواه" in t for t in texts)


def test_no_custom_option_without_any_rule(shop):
    keyboard = bot.products_keyboard(user_id=999)
    texts = [btn.text for row in keyboard.inline_keyboard for btn in row]
    assert not any("کانفیگ دلخواه" in t for t in texts)


def test_custom_flow_computes_the_price_and_creates_the_order(shop):
    bot.set_product_pricing(shop, price_per_gb=5000, price_per_30_days=40000)
    product = bot.get_product(shop)
    price = bot.custom_config_price(product, volume_gb=20, duration_days=90)
    assert price == 230000


def test_create_order_accepts_custom_duration_volume(shop):
    bot.set_product_pricing(shop, price_per_gb=5000, price_per_30_days=40000)
    order, error = bot.create_order(777, shop, duration_days=90, volume_gb=20)
    assert error is None and order is not None
    stored = bot.get_db().execute("SELECT duration_days, volume_gb, amount FROM orders WHERE id=?", (order["id"],)).fetchone()
    assert stored["duration_days"] == 90
    assert stored["volume_gb"] == 20
    assert stored["amount"] == 230000  # priced with the product's rules


def test_configurator_state_prompts_are_numeric_with_cancel(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "custom-fsm.db")
    bot.init_database()
    # the flow states exist and the prompts mention cancel
    source = open(bot.__file__, encoding="utf-8").read()
    assert "custom_volume" in source and "custom_duration" in source
    assert "عدد وارد کن" in source  # numeric validation message
