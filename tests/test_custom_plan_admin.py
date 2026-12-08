"""Admin keyboards and the custom plan.

'کانفیگ دلخواه' is its own catalogue item. In the bot's admin menus it must
not be treated as a fixed product:

- '✏️ ویرایش Config' (Telegram) must not list it: that flow rewrites a row as
  a fixed product. Plans are edited in the web panel.
- '🗑 حذف/غیرفعال‌کردن' must list it (it is the way to take a plan off sale
  from the bot) and say what it is.
- '📦 stock' view must not describe a plan as a fixed-size panel product.
- The products report must show a plan's base price and minimums, not
  pretend they are a fixed size.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("REQUIRED_CHANNEL", "")

import asyncio

import pytest

import bot

ADMIN = 1


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "admin-plan.db")
    bot.init_database()
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("VIP", panel_id, [1])
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, category_id)
    plan_id = bot.create_custom_plan("کانفیگ دلخواه", category_id, 5, 30, 80000, price_per_gb=4000)
    return type("Store", (), {"category_id": category_id, "product_id": product_id, "plan_id": plan_id})


def _callback(data, user_id=ADMIN):
    callback = type("C", (), {})()
    callback.data = data
    callback.from_user = type("U", (), {"id": user_id, "username": "boss", "first_name": "Boss"})()
    callback.message = type("M", (), {})()
    callback.message.from_user = callback.from_user
    callback.alerts, callback.message.sent, callback.message.edits = [], [], []

    async def answer(text=None, show_alert=False):
        callback.alerts.append((text, show_alert))

    async def reply(text=None, **kwargs):
        callback.message.sent.append((text, kwargs))

    async def edit_text(text=None, **kwargs):
        callback.message.edits.append((text, kwargs))

    callback.answer = answer
    callback.message.answer = reply
    callback.message.edit_text = edit_text
    return callback


class State:
    def __init__(self):
        self.data, self.state = {}, None

    async def set_state(self, value):
        self.state = value

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def get_data(self):
        return dict(self.data)

    async def clear(self):
        self.data, self.state = {}, None


def _texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def test_telegram_product_edit_list_leaves_plans_out(store):
    texts = _texts(bot.product_edit_keyboard())
    assert "✏️ ۱ ماهه" in texts
    assert not any("کانفیگ دلخواه" in t for t in texts), texts


def test_telegram_product_edit_refuses_a_plan_id(store):
    """A stale button or a hand-typed id must not turn a plan into a product."""
    state = State()
    callback = _callback(f"product_edit:{store.plan_id}")
    asyncio.run(bot.product_edit_callback(callback, state))
    assert state.state is None, "the fixed-product edit flow must not start for a plan"
    assert callback.alerts and "کانفیگ دلخواه" in callback.alerts[-1][0]
    row = bot.get_db().execute("SELECT name, kind, price, duration_days, volume_gb FROM products WHERE id=?", (store.plan_id,)).fetchone()
    assert dict(row) == {"name": "کانفیگ دلخواه", "kind": "custom", "price": 80000, "duration_days": 30, "volume_gb": 5.0}


def test_telegram_product_edit_still_works_for_products(store):
    state = State()
    callback = _callback(f"product_edit:{store.product_id}")
    asyncio.run(bot.product_edit_callback(callback, state))
    assert state.state == bot.AdminStates.waiting_product_edit_name
    assert state.data["edit_product_id"] == store.product_id


def test_telegram_delete_list_includes_the_plan_labelled(store):
    texts = _texts(bot.product_delete_keyboard())
    assert "🗑 ۱ ماهه" in texts
    assert any("کانفیگ دلخواه" in t and "🧩" in t for t in texts), texts


def test_telegram_delete_takes_a_plan_off_sale_and_orders_keep_their_link(store):
    """Disabling a plan removes it from the buy list; past orders still resolve."""
    state = State()
    asyncio.run(bot.custom_config_pick(_callback(f"custom_config:{store.plan_id}", user_id=7), state))
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    message.text = "20"
    message.sent = []

    async def reply(text=None, **kwargs):
        message.sent.append((text, kwargs))

    message.answer = reply
    asyncio.run(bot.custom_config_volume(message, state))
    message.text = "30"
    asyncio.run(bot.custom_config_duration(message, state))
    order_id = bot.get_db().execute("SELECT id FROM orders").fetchone()[0]

    callback = _callback(f"product_delete:{store.plan_id}")
    asyncio.run(bot.product_delete_callback(callback))
    confirm = _callback(f"product_delete_confirm:{store.plan_id}")
    asyncio.run(bot.product_delete_confirm_callback(confirm))

    row = bot.get_db().execute("SELECT active, kind FROM products WHERE id=?", (store.plan_id,)).fetchone()
    assert row["active"] == 0
    texts = [b.text for r in bot.products_keyboard(user_id=7).inline_keyboard for b in r]
    assert not any("کانفیگ دلخواه" in t for t in texts), texts
    # the paid-for order must still be readable
    assert bot.get_order(order_id)["product_name"] == "کانفیگ دلخواه"
    # and the plan can no longer be started
    state2 = State()
    late = _callback(f"custom_config:{store.plan_id}", user_id=8)
    asyncio.run(bot.custom_config_pick(late, state2))
    assert state2.state is None and late.alerts[-1][1] is True


def test_plan_cannot_be_started_while_its_panel_is_inactive(store):
    connection = bot.get_db()
    connection.execute("UPDATE xui_panels SET active = 0")
    connection.commit()
    connection.close()
    texts = [b.text for r in bot.products_keyboard(user_id=7).inline_keyboard for b in r]
    assert not any("کانفیگ دلخواه" in t for t in texts)


def test_stock_view_says_what_a_plan_is(store):
    callback = _callback(f"stock_product:{store.plan_id}")
    asyncio.run(bot.stock_product_callback(callback, State()))
    text = callback.message.sent[-1][0]
    assert "موجودی دستی ندارد" in text
    assert "کانفیگ دلخواه" in text and "حداقل" in text
    assert "Config با موفقیت" not in text


def test_products_report_describes_the_plan(store):
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": ADMIN, "username": "boss", "first_name": "Boss"})()
    message.sent = []

    async def reply(text=None, **kwargs):
        message.sent.append((text, kwargs))

    message.answer = reply
    asyncio.run(bot.products_report(message))
    text = message.sent[-1][0]
    plan_part = text[text.find("کانفیگ دلخواه"):]
    assert "قیمت پایه" in plan_part and "حداقل" in plan_part
    assert "۴٬۰۰۰" in plan_part or "4000" in plan_part  # the per-GB rate
