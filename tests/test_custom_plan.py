"""کانفیگ دلخواه as a SEPARATE catalogue item.

It is added from the products page with its own button (next to 'ساخت محصول
پنلی'), is linked to a category/panel like a product, carries a base price
plus minimum volume and duration, and shows up at the BOTTOM of the
Telegram buy list. Products no longer carry per-product pricing fields.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("REQUIRED_CHANNEL", "")

import asyncio

import pytest

import bot


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "plan.db")
    bot.init_database()
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("VIP", panel_id, [1])
    return type("Store", (), {"panel_id": panel_id, "category_id": category_id})


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "plan-web.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    monkeypatch.setattr(bot, "web_guard", lambda request: True)
    from fastapi.testclient import TestClient

    return TestClient(bot.app)


def _make_plan(store, **overrides):
    values = dict(
        name="کانفیگ دلخواه", category_id=store.category_id,
        min_volume_gb=5, min_duration_days=30, base_price=80000,
        price_per_gb=4000, price_per_day=None,
    )
    values.update(overrides)
    return bot.create_custom_plan(**values)


# --- creation -----------------------------------------------------------------------

def test_create_custom_plan(store):
    plan_id = _make_plan(store)
    plan = bot.get_product(plan_id)
    assert plan["name"] == "کانفیگ دلخواه"
    assert plan["kind"] == "custom"
    assert plan["category_id"] == store.category_id
    assert plan["active"] == 1


def test_plan_defaults_its_min_volume_and_duration(store):
    plan_id = _make_plan(store)
    plan = bot.get_product(plan_id)
    assert plan["volume_gb"] == 5 and plan["duration_days"] == 30
    assert plan["price"] == 80000


def test_plan_requires_a_live_category(store):
    with pytest.raises(ValueError):
        _make_plan(store, category_id=9999)
    with pytest.raises(ValueError):
        _make_plan(store, min_volume_gb=0)  # the minimum must be positive


def test_plan_name_must_be_unique(store):
    _make_plan(store)
    with pytest.raises(ValueError):
        _make_plan(store)


def test_plan_is_stored_as_active(store):
    plan_id = _make_plan(store)
    assert [p["id"] for p in bot.get_products()] == [plan_id]


# --- the web page: one button for the plan -----------------------------------------

def test_products_page_has_an_add_custom_plan_button(client):
    html = client.get("/admin?section=products").text
    assert "href='/admin/custom-plan/new'" in html
    assert "افزودن کانفیگ دلخواه" in html


def test_custom_plan_form_renders(client, store):
    html = client.get("/admin/custom-plan/new").text
    for field in ("name", "category_id", "min_volume_gb", "min_duration_days", "base_price", "price_per_gb", "price_per_day"):
        assert f"name='{field}'" in html or f"name=\"{field}\"" in html, field


def test_custom_plan_create_route(client, store):
    response = client.post(
        "/admin/custom-plan/new",
        data={
            "name": "کانفیگ دلخواه", "category_id": str(store.category_id),
            "min_volume_gb": "5", "min_duration_days": "30", "base_price": "80000",
            "price_per_gb": "4000", "price_per_day": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    plans = [p for p in bot.get_products() if p["kind"] == "custom"]
    assert len(plans) == 1
    assert plans[0]["price_per_gb"] == 4000
    assert plans[0]["price_per_day"] is None


def test_custom_plan_create_rejects_bad_numbers(client, store):
    response = client.post(
        "/admin/custom-plan/new",
        data={
            "name": "x", "category_id": str(store.category_id),
            "min_volume_gb": "0", "min_duration_days": "30", "base_price": "80000",
            "price_per_gb": "", "price_per_day": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200  # re-rendered with the error
    assert "بزرگ‌تر از صفر" in response.text
    assert bot.get_products() == []


def test_products_table_marks_the_plan(client, store):
    _make_plan(store)
    bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    html = client.get("/admin?section=products").text
    assert "کانفیگ دلخواه" in html
    assert "۱ ماهه" in html


def test_product_form_has_no_pricing_fields_anymore(client, store):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    html = client.get(f"/admin/product/{product_id}/edit").text
    assert "price_per_gb" not in html
    assert "قیمت هر گیگ اضافه" not in html


def test_plan_edit_form_shows_plan_fields(client, store):
    plan_id = _make_plan(store)
    html = client.get(f"/admin/product/{plan_id}/edit").text
    assert "price_per_gb" in html
    assert "min_volume_gb" in html
    assert "min_duration_days" in html


def test_plan_edit_saves_rules(client, store):
    plan_id = _make_plan(store)
    response = client.post(
        f"/admin/custom-plan/{plan_id}/edit",
        data={
            "name": "کانفیگ دلخواه", "category_id": str(store.category_id),
            "min_volume_gb": "10", "min_duration_days": "30", "base_price": "90000",
            "price_per_gb": "5000", "price_per_day": "1500",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    plan = bot.get_product(plan_id)
    assert plan["price_per_gb"] == 5000
    assert plan["price_per_day"] == 1500
    assert plan["volume_gb"] == 10
    assert plan["price"] == 90000


# --- pricing -------------------------------------------------------------------------

def test_base_price_at_the_minimum(store):
    plan_id = _make_plan(store)
    plan = bot.get_product(plan_id)
    assert bot.custom_config_price(plan, volume_gb=5, duration_days=30) == 80000


def test_extra_gb_and_extra_days(store):
    plan_id = _make_plan(store, price_per_gb=4000, price_per_day=1000)
    plan = bot.get_product(plan_id)
    # 5 GB / 30 days base; 20 GB / 45 days = +15 GB*4000 + 15 days*1000
    assert bot.custom_config_price(plan, volume_gb=20, duration_days=45) == 80000 + 60000 + 15000


def test_below_the_minimum_is_refused(store):
    plan_id = _make_plan(store)
    plan = bot.get_product(plan_id)
    with pytest.raises(ValueError):
        bot.custom_config_price(plan, volume_gb=1, duration_days=30)
    with pytest.raises(ValueError):
        bot.custom_config_price(plan, volume_gb=5, duration_days=7)


def test_partial_gb_is_allowed_and_priced_pro_rata(store):
    plan_id = _make_plan(store, price_per_gb=4000)
    plan = bot.get_product(plan_id)
    assert bot.custom_config_price(plan, volume_gb=5.5, duration_days=30) == 80000 + 2000


def test_a_plan_needs_at_least_one_rate(store):
    """Neither rate set would mean every size above the minimum is free: refused."""
    with pytest.raises(ValueError):
        _make_plan(store, price_per_gb=None, price_per_day=None)
    assert bot.get_products() == []


def test_a_single_rate_plan_sells_only_that_dimension(store):
    """A per-GB-only plan has a fixed duration: the other side stays at its minimum."""
    plan_id = _make_plan(store, price_per_gb=4000, price_per_day=None)
    plan = bot.get_product(plan_id)
    assert bot.custom_config_price(plan, volume_gb=50, duration_days=30) == 80000 + 45 * 4000


# --- telegram: bottom of the list ----------------------------------------------------

def _texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def test_plan_sits_at_the_bottom_of_the_buy_list(store):
    bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    bot.create_product("۳ ماهه", 90, 30, 120000, store.category_id)
    _make_plan(store)
    texts = _texts(bot.products_keyboard(user_id=999))
    assert len(texts) == 4  # 2 products + plan + close
    assert "کانفیگ دلخواه" in texts[-2]
    assert texts[-1] == "❌ بستن"


def test_plan_button_shows_the_base_price(store):
    _make_plan(store, base_price=80000)
    texts = _texts(bot.products_keyboard(user_id=999))
    assert "۸۰٬۰۰۰" in texts[-2]


def test_plan_only_store_does_not_open_a_fixed_product(store):
    """A catalogue with nothing but the plan must ask for volume, not sell the base."""
    _make_plan(store)
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    message.text = "🛒 خرید اشتراک"
    sent = []

    async def answer(text=None, **kwargs):
        sent.append((text, kwargs))

    message.answer = answer
    asyncio.run(bot.buy_start(message))
    texts = _texts(sent[-1][1]["reply_markup"])
    assert any("کانفیگ دلخواه" in t for t in texts)
    assert "روش پرداخت" not in sent[-1][0]


def test_plan_is_not_sold_as_a_fixed_product(store):
    plan_id = _make_plan(store)
    callback = type("C", (), {})()
    callback.data = f"buy:{plan_id}"
    callback.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    callback.message = type("M", (), {})()
    callback.message.from_user = callback.from_user
    alerts = []
    answered = []

    async def answer(text=None, show_alert=False):
        alerts.append((text, show_alert))

    async def reply(text=None, **kwargs):
        answered.append(text)

    callback.answer = answer
    callback.message.answer = reply
    asyncio.run(bot.buy_product_callback(callback))
    # the customer gets a lasting message (not a pop-up) and nothing is ordered
    assert answered and "حجم و مدت" in answered[0]
    connection = bot.get_db()
    assert connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    connection.close()


def _press(data, user_id=7):
    callback = type("C", (), {})()
    callback.data = data
    callback.from_user = type("U", (), {"id": user_id, "username": "u", "first_name": "U"})()
    callback.message = type("M", (), {})()
    callback.message.from_user = callback.from_user
    callback.alerts, callback.message.sent = [], []

    async def answer(text=None, show_alert=False):
        callback.alerts.append((text, show_alert))

    async def reply(text=None, **kwargs):
        callback.message.sent.append((text, kwargs))

    callback.answer = answer
    callback.message.answer = reply
    return callback


class FakeState:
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


def _text_message(text, user_id=7):
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": user_id, "username": "u", "first_name": "U"})()
    message.text = text
    message.sent = []

    async def answer(text=None, **kwargs):
        message.sent.append((text, kwargs))

    message.answer = answer
    return message


def test_full_plan_flow_creates_a_priced_order(store):
    plan_id = _make_plan(store, price_per_gb=4000, price_per_day=1000)
    state = FakeState()
    press = _press(f"custom_config:{plan_id}")
    asyncio.run(bot.custom_config_pick(press, state))
    assert state.state == bot.CustomConfigStates.waiting_volume

    asyncio.run(bot.custom_config_volume(_text_message("۲۰"), state))
    assert state.data["custom_volume"] == 20
    assert state.state == bot.CustomConfigStates.waiting_duration

    asyncio.run(bot.custom_config_duration(_text_message("45"), state))
    assert state.state is None
    order = bot.get_db().execute("SELECT amount, duration_days, volume_gb, status FROM orders").fetchone()
    assert dict(order) == {"amount": 80000 + 15 * 4000 + 15 * 1000, "duration_days": 45, "volume_gb": 20.0, "status": "pending_payment"}


def test_flow_rejects_values_below_the_plan_minimum(store):
    plan_id = _make_plan(store, min_volume_gb=5, min_duration_days=30)
    state = FakeState()
    asyncio.run(bot.custom_config_pick(_press(f"custom_config:{plan_id}"), state))

    too_small = _text_message("1")
    asyncio.run(bot.custom_config_volume(too_small, state))
    assert "حداقل" in too_small.sent[-1][0]
    assert state.state == bot.CustomConfigStates.waiting_volume  # still asking

    asyncio.run(bot.custom_config_volume(_text_message("5"), state))
    too_short = _text_message("10")
    asyncio.run(bot.custom_config_duration(too_short, state))
    assert "حداقل" in too_short.sent[-1][0]
    assert state.state == bot.CustomConfigStates.waiting_duration
    assert bot.get_db().execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_flow_accepts_persian_digits(store):
    plan_id = _make_plan(store)
    state = FakeState()
    asyncio.run(bot.custom_config_pick(_press(f"custom_config:{plan_id}"), state))
    asyncio.run(bot.custom_config_volume(_text_message("۵/۵"), state))
    assert state.data["custom_volume"] == 5.5


def test_flow_prompt_states_the_plan_minimum(store):
    plan_id = _make_plan(store, min_volume_gb=5, min_duration_days=30)
    state = FakeState()
    press = _press(f"custom_config:{plan_id}")
    asyncio.run(bot.custom_config_pick(press, state))
    prompt = press.message.sent[-1][0]
    assert "حداقل" in prompt and "۵" in prompt


def test_product_is_not_sold_through_the_plan_flow(store):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    state = FakeState()
    press = _press(f"custom_config:{product_id}")
    asyncio.run(bot.custom_config_pick(press, state))
    assert state.state is None
    assert press.alerts and press.alerts[-1][1] is True


def test_plan_order_screens_show_what_was_bought(store):
    """Card-to-card screen and the admin receipt show the chosen size, not the minimums."""
    plan_id = _make_plan(store, min_volume_gb=5, min_duration_days=30, price_per_gb=4000)
    state = FakeState()
    asyncio.run(bot.custom_config_pick(_press(f"custom_config:{plan_id}"), state))
    asyncio.run(bot.custom_config_volume(_text_message("20"), state))
    asyncio.run(bot.custom_config_duration(_text_message("30"), state))

    order = bot.get_order(bot.get_db().execute("SELECT id FROM orders").fetchone()[0])
    card = _press(f"pay_card:{order['id']}")
    asyncio.run(bot.pay_card_callback(card))
    text = card.message.sent[-1][0]
    assert "20" in text
    assert "5 GB" not in text

    admin_text = bot.order_admin_caption(bot.get_order(order["id"]))
    assert "20" in admin_text and "کانفیگ دلخواه" in admin_text
    assert "5 GB" not in admin_text


# --- the bought size/duration must be what every screen shows --------------------------

def _buy_plan(store, volume, days, user_id=7):
    plan_id = _make_plan(store, min_volume_gb=5, min_duration_days=30, price_per_gb=4000, price_per_day=1000)
    state = FakeState()
    asyncio.run(bot.custom_config_pick(_press(f"custom_config:{plan_id}", user_id), state))
    asyncio.run(bot.custom_config_volume(_text_message(str(volume), user_id), state))
    asyncio.run(bot.custom_config_duration(_text_message(str(days), user_id), state))
    return bot.get_db().execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()[0]


def _order_views(order_id):
    """The order as the two panel-facing queries return it."""
    order = bot.get_order(order_id)
    context = bot._xui_order_context(order_id)
    return {
        # price is the order's own amount; the plan's base price sits beside it
        "get_order": (
            order["duration_days"], order["volume_gb"],
            order["price"], order["amount"], order["product_price"],
        ),
        "context": (context["duration_days"], context["volume_gb"]),
    }


def test_the_order_row_is_the_single_source_of_size_duration_price(store):
    order_id = _buy_plan(store, 20, 45)
    views = _order_views(order_id)
    bought = 80000 + 15 * 4000 + 15 * 1000
    assert views["get_order"] == (45, 20.0, bought, bought, 80000), views
    assert views["context"] == (45, 20.0), views


def test_wallet_payment_provisions_the_bought_size(store, monkeypatch):
    order_id = _buy_plan(store, 20, 45, user_id=42)
    provisioned = {}

    async def fake_provision(context, email, days, volume_gb, telegram_id):
        provisioned.update(email=email, days=days, volume_gb=volume_gb, telegram_id=telegram_id)
        return {"links": ["https://p.example/sub/abc"], "sub_id": "abc", "subscription_url": "https://p.example/sub/abc", "email": email}

    monkeypatch.setattr(bot, "provision_xui_subscription", fake_provision)

    async def fake_send(telegram_id, title, links, product_name, duration_days, volume_gb, price=None):
        provisioned["sent"] = dict(telegram_id=telegram_id, product_name=product_name, duration_days=duration_days, volume_gb=volume_gb, price=price)

    monkeypatch.setattr(bot, "send_subscription_to_user", fake_send)
    bot.save_user(type("U", (), {"id": 42, "username": "u", "first_name": "U"})())
    bot.adjust_balance(42, 500000, "topup", note="x")
    callback = _press(f"pay_wallet:{order_id}", user_id=42)
    asyncio.run(bot.pay_wallet_callback(callback))
    assert provisioned["days"] == 45 and provisioned["volume_gb"] == 20.0, provisioned
    assert provisioned["sent"]["duration_days"] == 45 and provisioned["sent"]["volume_gb"] == 20.0


def test_admin_receipt_shows_the_bought_size_not_the_plan_minimum(store):
    order_id = _buy_plan(store, 20, 45)
    caption = bot.order_admin_caption(bot.get_order(order_id))
    assert "کانفیگ دلخواه" in caption
    assert "45" in caption and "20" in caption
    assert "30 روز" not in caption and "5 GB" not in caption and "5.0 GB" not in caption


def test_card_screen_shows_the_bought_size_and_price(store):
    order_id = _buy_plan(store, 20, 45)
    card = _press(f"pay_card:{order_id}")
    asyncio.run(bot.pay_card_callback(card))
    text = card.message.sent[-1][0]
    assert "⏳ مدت: " in text and "45" in text and "20.0 GB" in text
    assert "30 روز" not in text and "5.0 GB" not in text
    assert "155,000" in text  # the order amount, in the digits this screen uses


def test_my_subscriptions_shows_the_bought_size(store):
    order_id = _buy_plan(store, 20, 45)
    connection = bot.get_db()
    connection.execute("UPDATE orders SET status='approved', approved_at=?, subscription_url='https://p.example/sub/x' WHERE id=?", (bot.now_text(), order_id))
    connection.commit()
    connection.close()
    rows = bot.get_user_approved_orders(7)
    assert [(r["duration_days"], r["volume_gb"]) for r in rows] == [(45, 20.0)]
