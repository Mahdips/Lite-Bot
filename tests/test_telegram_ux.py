"""Telegram UX: simple, necessary options only.

- Buying shows the payment step directly when exactly one product is active
  (two taps less), and the category header only when there are several.
- The wallet button is hidden when the balance cannot cover the price; the
  user sees the balance and the top-up path instead of an error.
- The free-trial button only appears when a trial is actually available.
- The receipt prompt offers a cancel button (review #14).
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import pytest

import bot


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "ux.db")
    bot.init_database()
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    panel_id = bot.create_xui_panel("P", "https://p.example", "token12345", "https://sub.example/sub/{sub_id}")
    category_id = bot.create_category("آلمان", panel_id, [1])
    return type("Shop", (), {"panel_id": panel_id, "category_id": category_id})


def _message(text, user_id=7):
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": user_id, "username": "u", "first_name": "U"})()
    message.text = text
    message.sent = []

    async def answer(text, **kwargs):
        message.sent.append((text, kwargs))

    message.answer = answer
    return message


class FakeCallback:
    def __init__(self, data, user_id=7):
        self.data = data
        self.from_user = type("U", (), {"id": user_id, "username": "u", "first_name": "U"})()
        self.from_user.id = user_id
        self.answered = []
        self.message = type("M", (), {})()
        self.message.from_user = self.from_user
        self.message.sent = []
        self.message.answer = self._answer

    async def _answer(self, text, **kwargs):
        self.message.sent.append((text, kwargs))

    async def answer(self, text=None, show_alert=False):
        self.answered.append((text, show_alert))


# --- buy: single product goes straight to payment ------------------------------

def test_single_product_skips_the_product_list(shop):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, shop.category_id)
    message = _message("🛒 خرید اشتراک")
    asyncio.run(bot.buy_start(message))
    text, kwargs = message.sent[-1]
    # the message IS the product summary + payment methods, not a product list
    assert "۱ ماهه" in text and "روش پرداخت" in text
    keyboard_texts = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert any("کیف پول" in t for t in keyboard_texts)
    assert "محصول موردنظر را انتخاب کن" not in text


def test_several_products_still_show_the_list(shop):
    bot.create_product("۱ ماهه", 30, 10, 50000, shop.category_id)
    bot.create_product("۳ ماهه", 90, 30, 120000, shop.category_id)
    message = _message("🛒 خرید اشتراک")
    asyncio.run(bot.buy_start(message))
    text, kwargs = message.sent[-1]
    assert "محصول موردنظر را انتخاب کن" in text
    keyboard_texts = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert any("۳ ماهه" in t for t in keyboard_texts)


def test_one_category_header_is_not_repeated_per_product(shop):
    bot.create_product("۱ ماهه", 30, 10, 50000, shop.category_id)
    bot.create_product("۳ ماهه", 90, 30, 120000, shop.category_id)
    message = _message("🛒 خرید اشتراک")
    asyncio.run(bot.buy_start(message))
    text, _ = message.sent[-1]
    assert text.count("آلمان") == 0  # one category: no header rows at all


# --- wallet button only when affordable ----------------------------------------

def test_wallet_button_hidden_when_balance_is_too_low(shop):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, shop.category_id)
    bot.save_user(type("U", (), {"id": 7, "username": "u", "first_name": "U"})())
    callback = FakeCallback(f"buy:{product_id}")
    asyncio.run(bot.buy_product_callback(callback))
    text, kwargs = callback.message.sent[0]
    keyboard_texts = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert not any(t.startswith("👛") for t in keyboard_texts), keyboard_texts
    assert any(t.startswith("➕") for t in keyboard_texts), keyboard_texts


def test_wallet_button_shown_when_balance_covers_the_price(shop):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, shop.category_id)
    bot.save_user(type("U", (), {"id": 7, "username": "u", "first_name": "U"})())
    bot.adjust_balance(7, 60000, "topup", note="x")
    callback = FakeCallback(f"buy:{product_id}")
    asyncio.run(bot.buy_product_callback(callback))
    text, kwargs = callback.message.sent[0]
    keyboard_texts = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert any(t.startswith("👛") for t in keyboard_texts)


# --- the free-trial button reflects availability -------------------------------

def test_trial_button_hidden_when_trial_is_not_configured(shop):
    keyboard = bot.get_main_keyboard()
    texts = [b.text for row in keyboard.keyboard for b in row]
    assert not any("تست رایگان" in t for t in texts)


def test_trial_button_shown_when_trial_is_configured(shop):
    bot.save_trial_settings(shop.category_id, 3, 1)
    keyboard = bot.get_main_keyboard()
    texts = [b.text for row in keyboard.keyboard for b in row]
    assert any("تست رایگان" in t for t in texts)


def test_trial_button_hidden_when_configured_but_exhausted(shop):
    # configured, but the trial category was later disabled -> nothing to give
    bot.save_trial_settings(shop.category_id, 3, 1)
    connection = bot.get_db()
    connection.execute("UPDATE categories SET active = 0 WHERE id = ?", (shop.category_id,))
    connection.commit()
    connection.close()
    keyboard = bot.get_main_keyboard()
    texts = [b.text for row in keyboard.keyboard for b in row]
    assert not any("تست رایگان" in t for t in texts)


# --- the receipt prompt has a cancel button (#14) -------------------------------

def test_receipt_prompt_offers_cancel(shop):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, shop.category_id)
    bot.save_user(type("U", (), {"id": 7, "username": "u", "first_name": "U"})())
    order, error = bot.create_order(7, product_id)
    assert error is None, error
    callback = FakeCallback(f"pay_card:{order['id']}")
    asyncio.run(bot.pay_card_callback(callback))
    text, kwargs = callback.message.sent[-1]
    assert "رسید" in text
    keyboard_texts = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert any("لغو" in t for t in keyboard_texts)
