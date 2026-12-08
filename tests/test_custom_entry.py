"""'حجم دلخواه' as its own product-style entry in the buy flow.

The user wants a SEPARATE product the customer taps, which then asks for
volume (GB) and duration (days). It is not a new product row — it is a
dedicated inline entry in the buy keyboard (and reachable when only one
product exists too), enabled per-product by that product's pricing rules:

- each product with pricing rules contributes its own 'حجم دلخواه' button
  (its base price and rules name the price);
- pressing it runs the same CustomConfigStates flow (volume → duration →
  payment screen with the computed price);
- products without rules keep their plain fixed-price buttons.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import pytest

import bot


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "custom-entry.db")
    bot.init_database()
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("عمومی", panel_id, [1])
    product_id = bot.create_product("ماهانه", 30, 10, 100000, category_id)
    bot.set_product_pricing(product_id, price_per_gb=5000, price_per_30_days=40000)
    return product_id


def test_products_keyboard_shows_a_custom_entry_per_product(shop):
    keyboard = bot.products_keyboard(user_id=999)
    texts = [btn.text for row in keyboard.inline_keyboard for btn in row]
    # the entry is a product-styled option, not a generic footer button
    assert any("حجم دلخواه" in t for t in texts), texts
    custom_btn = [b for row in keyboard.inline_keyboard for b in row if "حجم دلخواه" in b.text][0]
    assert custom_btn.callback_data.startswith("custom_config:")


def test_custom_entry_not_offered_without_rules(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "no-rules.db")
    bot.init_database()
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    cat_id = bot.create_category("عمومی", panel_id, [1])
    bot.create_product("ماهانه", 30, 10, 100000, cat_id)
    keyboard = bot.products_keyboard(user_id=999)
    texts = [btn.text for row in keyboard.inline_keyboard for btn in row]
    assert not any("حجم دلخواه" in t for t in texts), texts


def test_buy_start_with_one_product_still_offers_custom(tmp_path, monkeypatch):
    """The single-product shortcut must not hide the custom entry."""
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "single.db")
    bot.init_database()
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    cat_id = bot.create_category("عمومی", panel_id, [1])
    product_id = bot.create_product("ماهانه", 30, 10, 100000, cat_id)
    bot.set_product_pricing(product_id, price_per_gb=5000, price_per_30_days=40000)
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    message.text = "🛒 خرید اشتراک"
    sent = []

    async def answer(text=None, **kwargs):
        sent.append(kwargs.get("reply_markup"))

    message.answer = answer
    asyncio.run(bot.buy_start(message))
    markup = sent[-1]
    texts = [btn.text for row in markup.inline_keyboard for btn in row]
    assert any("حجم دلخواه" in t for t in texts), texts


def test_custom_flow_starts_from_the_entry(shop, tmp_path, monkeypatch):
    # recreate the product in THIS test's own db (shop's fixture db is separate)
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "flow.db")
    bot.init_database()
    panel_id = bot.create_xui_panel("P2", "https://p2.example", "tok123456789", "https://sub2.example/{sub_id}")
    category_id = bot.create_category("عمومی2", panel_id, [1])
    shop = bot.create_product("ماهانه", 30, 10, 100000, category_id)
    bot.set_product_pricing(shop, price_per_gb=5000, price_per_30_days=40000)
    from aiogram.types import CallbackQuery, InlineKeyboardMarkup

    callback = type("C", (), {})()
    callback.data = f"custom_config:{shop}"
    callback.message = type("M", (), {})()
    answered = []
    alerts = []

    async def answer_(text=None, **kwargs):
        answered.append((text, kwargs))

    async def cb_answer(text=None, show_alert=False):
        alerts.append((text, show_alert))

    callback.message.answer = answer_
    callback.answer = cb_answer
    storage = {}

    class FakeState:
        async def set_state(self, value):
            storage["state"] = value

        async def update_data(self, **kwargs):
            storage.setdefault("data", {}).update(kwargs)

    asyncio.run(bot.custom_config_pick(callback, FakeState()))
    assert alerts == [(None, False)], alerts  # no error popup
    assert storage["state"] == bot.CustomConfigStates.waiting_volume
    assert storage["data"]["custom_product_id"] == shop
    text, kwargs = answered[-1]
    assert "حجم" in text and "GB" in text


def test_end_to_end_custom_buy_produces_a_snapshot_order(shop):
    bot.set_product_pricing(shop, price_per_gb=5000, price_per_30_days=40000)
    order, error = bot.create_order(555, shop, duration_days=60, volume_gb=15)
    assert error is None
    assert order["amount"] == 100000 + 5000 * 5 + 40000  # 5 extra GB + 1 extra month
    stored = bot.get_db().execute(
        "SELECT duration_days, volume_gb FROM orders WHERE id=?", (order["id"],)
    ).fetchone()
    assert stored["duration_days"] == 60 and stored["volume_gb"] == 15
