"""کانفیگ دلخواه: size × price-per-GB, with a per-30-days discount.

The admin sets, on the web panel:
- minimum and maximum volume (GB), maximum duration in days (the minimum
  duration is always 1), the price per GB, and a discount percent.
- Price = volume × price-per-GB. Duration does not change it, except that a
  duration longer than 30 days earns that percent off the total once for
  every extra 30 days (31-60: once, 61-90: twice, ...).
There is no base price and no per-day price.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("REQUIRED_CHANNEL", "")

import asyncio
import sqlite3

import pytest

import bot

PLAN = dict(
    name="حجم دلخواه", min_volume_gb=5, max_volume_gb=100, max_days=90,
    price_per_gb=5000, discount_percent=3,
)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "plan.db")
    bot.init_database()
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("VIP", panel_id, [1])
    return type("Store", (), {"panel_id": panel_id, "category_id": category_id})


def _authed_client():
    from fastapi.testclient import TestClient
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    csrf = bot._get_csrf_token(type("Req", (), {"cookies": {bot.WEB_SESSION_COOKIE: "test-session"}})())
    c.headers.update({"X-CSRF-Token": csrf})
    return c


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "plan-web.db")
    bot.init_database()
    return _authed_client()


def _make_plan(store, **overrides):
    values = dict(PLAN)
    values["category_id"] = store.category_id
    values.update(overrides)
    return bot.create_custom_plan(**values)


def _legacy_plan(store):
    """What the previous model stored: a base price, no max volume/days/discount."""
    plan_id = bot.create_product("طرح قدیمی", 1, 1, 4000, store.category_id)
    connection = bot.get_db()
    connection.execute("UPDATE products SET kind='custom', price_per_gb=5000 WHERE id=?", (plan_id,))
    connection.commit()
    connection.close()
    return plan_id


# --- doubles ---------------------------------------------------------------------------

def _texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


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


def _start(plan_id, user_id=7):
    state = FakeState()
    press = _press(f"custom_config:{plan_id}", user_id)
    asyncio.run(bot.custom_config_pick(press, state))
    return state, press


def _order(plan_id, volume, days, user_id=7):
    state, press = _start(plan_id, user_id)
    asyncio.run(bot.custom_config_volume(_text_message(str(volume), user_id), state))
    asyncio.run(bot.custom_config_duration(_text_message(str(days), user_id), state))
    return state, press


# --- what the admin sets ------------------------------------------------------------------

def test_create_stores_the_new_fields(store):
    plan = bot.get_product(_make_plan(store))
    assert plan["kind"] == "custom" and plan["name"] == "حجم دلخواه"
    assert plan["volume_gb"] == 5 and plan["max_volume_gb"] == 100
    assert plan["max_days"] == 90 and plan["price_per_gb"] == 5000
    assert plan["extra_30d_discount_percent"] == 3


def test_the_minimum_duration_is_always_one_day(store):
    plan = bot.get_product(_make_plan(store))
    assert plan["duration_days"] == 1
    assert "min_duration_days" not in plan.keys()


def test_price_column_holds_the_smallest_package_for_display(store):
    plan = bot.get_product(_make_plan(store))
    assert plan["price"] == 25000  # 5 GB × 5000


def test_discount_percent_is_optional_and_means_no_discount(store):
    plan = bot.get_product(_make_plan(store, discount_percent=""))
    assert plan["extra_30d_discount_percent"] == 0
    assert bot.custom_config_price(plan, 10, 90) == 50000


@pytest.mark.parametrize("overrides, message", [
    ({"name": "   "}, "نام"),
    ({"min_volume_gb": 0}, "بزرگ‌تر از صفر"),
    ({"min_volume_gb": 50, "max_volume_gb": 10}, "کمتر از حداقل"),
    ({"max_days": 0}, "دست‌کم ۱"),
    ({"price_per_gb": 0}, "قیمت هر گیگ"),
    ({"price_per_gb": ""}, "قیمت هر گیگ"),
    ({"discount_percent": 120}, "بین ۰ تا ۱۰۰"),
    ({"discount_percent": -1}, "بین ۰ تا ۱۰۰"),
    ({"max_volume_gb": "abc"}, "عدد"),
    ({"category_id": 9999}, "دسته"),
])
def test_bad_values_are_refused_with_a_message(store, overrides, message):
    with pytest.raises(ValueError) as error:
        _make_plan(store, **overrides)
    assert message in str(error.value)
    assert bot.get_products() == []


def test_a_discount_that_would_zero_the_price_is_refused(store):
    # 3650 days = 121 extra 30-day steps; 121 × 10% would make it free
    with pytest.raises(ValueError) as error:
        _make_plan(store, max_days=3650, discount_percent=10)
    assert "صفر" in str(error.value)
    assert bot.get_products() == []
    # 12 steps × 3% is fine
    assert _make_plan(store, max_days=365, discount_percent=3)


def test_edit_updates_every_field(store):
    plan_id = _make_plan(store)
    assert bot.update_custom_plan(
        plan_id, "حجم آزاد", store.category_id,
        min_volume_gb=10, max_volume_gb=200, max_days=180, price_per_gb=6000, discount_percent=2,
    )
    plan = bot.get_product(plan_id)
    assert (plan["name"], plan["volume_gb"], plan["max_volume_gb"], plan["max_days"]) == ("حجم آزاد", 10, 200, 180)
    assert (plan["price_per_gb"], plan["extra_30d_discount_percent"], plan["price"]) == (6000, 2, 60000)
    assert plan["duration_days"] == 1


# --- pricing ------------------------------------------------------------------------------

def test_price_is_volume_times_price_per_gb_for_up_to_30_days(store):
    plan = bot.get_product(_make_plan(store))
    for days in (1, 7, 29, 30):
        assert bot.custom_config_price(plan, 7, days) == 35000


def test_more_than_30_days_takes_the_percent_off_once_per_extra_30_days(store):
    plan = bot.get_product(_make_plan(store))  # 3%
    assert bot.custom_config_price(plan, 10, 30) == 50000
    assert bot.custom_config_price(plan, 10, 31) == 48500   # 1 step
    assert bot.custom_config_price(plan, 10, 60) == 48500
    assert bot.custom_config_price(plan, 10, 61) == 47000   # 2 steps
    assert bot.custom_config_price(plan, 10, 90) == 47000
    with pytest.raises(ValueError):
        bot.custom_config_price(plan, 10, 91)  # beyond this plan's maximum

    longer = bot.get_product(_make_plan(store, name="ساله", max_days=365))
    assert bot.custom_config_price(longer, 10, 120) == 45500  # 3 steps
    assert bot.custom_config_price(longer, 10, 365) == 32000  # 12 steps: 50000 × (1 − 36%)


def test_zero_percent_means_no_discount_at_any_duration(store):
    plan = bot.get_product(_make_plan(store, max_days=365, discount_percent=0))
    assert bot.custom_config_price(plan, 10, 365) == 50000


def test_discount_is_rounded_to_whole_toman(store):
    plan = bot.get_product(_make_plan(store, price_per_gb=11111))
    assert bot.custom_config_price(plan, 7, 45) == round(77777 * 0.97)  # 75,444 stays whole toman
    # A fractional size: the base is rounded first (7.003 × 11,111 = 77,810) and the
    # discount is taken from that, so the three numbers on the screen always add up.
    quote = bot.custom_plan_quote(plan, 7.003, 45)
    assert quote["volume_price"] == 77810
    assert quote["price"] == round(77810 * 0.97)
    assert quote["volume_price"] - quote["discount_amount"] == quote["price"]


def test_fractional_volume_is_priced_pro_rata(store):
    plan = bot.get_product(_make_plan(store))
    assert bot.custom_config_price(plan, 7.5, 30) == 37500


def test_quote_shows_the_breakdown(store):
    plan = bot.get_product(_make_plan(store))
    assert bot.custom_plan_quote(plan, 10, 60) == {
        "volume_price": 50000, "discount_percent": 3, "discount_amount": 1500, "price": 48500,
    }
    assert bot.custom_plan_quote(plan, 10, 30)["discount_amount"] == 0


def test_sizes_and_durations_outside_the_plan_are_refused(store):
    plan = bot.get_product(_make_plan(store))
    assert bot.custom_config_price(plan, 5, 90) == 23500   # the corners are allowed: 25000 − 2×3%
    assert bot.custom_config_price(plan, 100, 1) == 500000
    for volume, days in ((4, 30), (101, 30), (10, 0), (10, 91)):
        with pytest.raises(ValueError):
            bot.custom_config_price(plan, volume, days)


def test_non_numbers_are_refused(store):
    plan = bot.get_product(_make_plan(store))
    for volume, days in (("abc", 30), (10, "abc"), (None, 30)):
        with pytest.raises(ValueError):
            bot.custom_config_price(plan, volume, days)


def test_an_ordinary_product_is_not_priced_as_a_plan(store):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    with pytest.raises(ValueError):
        bot.custom_config_price(bot.get_product(product_id), 10, 30)


# --- the database upgrade ----------------------------------------------------------------

def test_init_database_adds_the_new_columns_to_an_existing_db(tmp_path, monkeypatch):
    db = tmp_path / "old.db"
    monkeypatch.setattr(bot, "DATABASE_FILE", db)
    bot.init_database()
    connection = sqlite3.connect(db)
    for column in ("max_volume_gb", "max_days", "extra_30d_discount_percent"):
        connection.execute(f"ALTER TABLE products DROP COLUMN {column}")
    connection.commit()
    connection.close()

    bot.init_database()

    connection = sqlite3.connect(db)
    names = {row[1] for row in connection.execute("PRAGMA table_info(products)")}
    connection.close()
    assert {"max_volume_gb", "max_days", "extra_30d_discount_percent"} <= names


def test_a_plan_saved_under_the_old_model_needs_completing_first(store):
    plan_id = _legacy_plan(store)
    plan = bot.get_product(plan_id)
    assert bot.is_custom_plan(plan)
    assert not bot.custom_plan_is_complete(plan)
    with pytest.raises(ValueError):
        bot.custom_config_price(plan, 7, 30)

    # completing it with the new fields makes it sellable
    bot.update_custom_plan(
        plan_id, "طرح قدیمی", store.category_id,
        min_volume_gb=1, max_volume_gb=50, max_days=60, price_per_gb=5000, discount_percent=2,
    )
    plan = bot.get_product(plan_id)
    assert bot.custom_plan_is_complete(plan)
    assert plan["price"] == 5000  # 1 GB × 5000: the old base price is gone
    assert bot.custom_config_price(plan, 7, 45) == 35000 - 700


# --- telegram: the buy list ---------------------------------------------------------------

def test_plan_sits_at_the_bottom_of_the_buy_list_with_its_per_gb_price(store):
    bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    bot.create_product("۳ ماهه", 90, 30, 120000, store.category_id)
    _make_plan(store)
    texts = _texts(bot.products_keyboard(user_id=999))
    assert len(texts) == 4
    assert "کانفیگ" not in texts[0] and "کانفیگ" not in texts[1]
    # emoji, RLM base, then name and price each sealed (same shape as product buttons)
    assert texts[2] == "🧩 \u200f\u2067حجم دلخواه\u2069 | هر گیگ \u2067۵٬۰۰۰ تومان\u2069"
    assert texts[3] == "❌ بستن"


def test_an_incomplete_plan_is_not_offered_to_customers(store):
    _legacy_plan(store)
    texts = _texts(bot.products_keyboard(user_id=999))
    assert not any("طرح قدیمی" in t for t in texts), texts


def test_a_store_with_only_a_plan_asks_for_the_size(store):
    _make_plan(store)
    message = _text_message("🛒 خرید اشتراک")
    asyncio.run(bot.buy_start(message))
    text, kwargs = message.sent[-1]
    assert "روش پرداخت" not in text
    assert _texts(kwargs["reply_markup"])[-2].startswith("🧩")


def test_plan_cannot_be_bought_as_a_fixed_product(store):
    plan_id = _make_plan(store)
    callback = _press(f"buy:{plan_id}")
    asyncio.run(bot.buy_product_callback(callback))
    assert callback.message.sent and "حجم و مدت" in callback.message.sent[0][0]
    connection = bot.get_db()
    assert connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    connection.close()


def test_an_ordinary_product_cannot_be_started_as_a_plan(store):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    state, press = _start(product_id)
    assert state.state is None
    assert press.alerts and press.alerts[-1][1] is True


def test_plan_cannot_be_started_while_its_panel_is_inactive(store):
    plan_id = _make_plan(store)
    connection = bot.get_db()
    connection.execute("UPDATE xui_panels SET active = 0")
    connection.commit()
    connection.close()
    texts = _texts(bot.products_keyboard(user_id=7))
    assert not any("حجم دلخواه" in t for t in texts)
    state, press = _start(plan_id)
    assert state.state is None


# --- telegram: the size and duration prompts ----------------------------------------------

def test_volume_prompt_states_the_range_and_the_per_gb_price(store):
    plan_id = _make_plan(store)
    state, press = _start(plan_id)
    assert state.state == bot.CustomConfigStates.waiting_volume
    prompt = press.message.sent[-1][0]
    assert "۵" in prompt and "۱۰۰" in prompt and "۵٬۰۰۰" in prompt


@pytest.mark.parametrize("text", ["1", "4", "101", "abc", "", "۰"])
def test_volume_outside_the_range_is_refused_and_asked_again(store, text):
    plan_id = _make_plan(store)
    state, _ = _start(plan_id)
    message = _text_message(text)
    asyncio.run(bot.custom_config_volume(message, state))
    assert state.state == bot.CustomConfigStates.waiting_volume
    assert "custom_volume" not in state.data
    reply = message.sent[-1][0]
    assert "فقط عدد" in reply or "حداقل حجم" in reply or "حداکثر حجم" in reply


def test_volume_accepts_the_corners_and_persian_digits(store):
    plan_id = _make_plan(store)
    for text, expected in (("5", 5.0), ("۱۰۰", 100.0), ("۷/۵", 7.5), ("7.5", 7.5)):
        state, _ = _start(plan_id)
        asyncio.run(bot.custom_config_volume(_text_message(text), state))
        assert state.data["custom_volume"] == expected, text
        assert state.state == bot.CustomConfigStates.waiting_duration


def test_duration_prompt_states_the_maximum_and_the_discount_rule(store):
    plan_id = _make_plan(store)
    state, _ = _start(plan_id)
    message = _text_message("10")
    asyncio.run(bot.custom_config_volume(message, state))
    prompt = message.sent[-1][0]
    assert "۹۰" in prompt and "۳٪" in prompt and "۳۰ روز" in prompt


def test_duration_prompt_has_no_discount_sentence_when_percent_is_zero(store):
    plan_id = _make_plan(store, discount_percent=0)
    state, _ = _start(plan_id)
    message = _text_message("10")
    asyncio.run(bot.custom_config_volume(message, state))
    assert "تخفیف" not in message.sent[-1][0]


@pytest.mark.parametrize("text", ["0", "91", "abc", "", "۲/۵"])
def test_duration_outside_the_range_is_refused_and_asked_again(store, text):
    plan_id = _make_plan(store)
    state, _ = _start(plan_id)
    asyncio.run(bot.custom_config_volume(_text_message("10"), state))
    message = _text_message(text)
    asyncio.run(bot.custom_config_duration(message, state))
    assert state.state == bot.CustomConfigStates.waiting_duration
    reply = message.sent[-1][0]
    assert "فقط عدد" in reply or "حداکثر مدت" in reply or "بزرگ‌تر از صفر" in reply


def test_full_flow_creates_an_order_with_the_discounted_price(store):
    plan_id = _make_plan(store)
    state, _ = _order(plan_id, 10, 60)
    assert state.state is None
    connection = bot.get_db()
    row = connection.execute("SELECT amount, duration_days, volume_gb, status FROM orders").fetchone()
    connection.close()
    assert dict(row) == {"amount": 48500, "duration_days": 60, "volume_gb": 10.0, "status": "pending_payment"}


def test_summary_shows_the_price_and_the_discount(store):
    plan_id = _make_plan(store)
    state, _ = _start(plan_id)
    asyncio.run(bot.custom_config_volume(_text_message("10"), state))
    message = _text_message("60")
    asyncio.run(bot.custom_config_duration(message, state))
    text = message.sent[-1][0]
    assert "📦 حجم دلخواه" in text
    assert "حجم: <b>۱۰</b> گیگ × ۵٬۰۰۰ = <b>۵۰٬۰۰۰</b> تومان" in text
    assert "مدت: <b>۶۰</b> روز" in text
    assert "🏷 تخفیف بیش از ۳۰ روز (۳٪): <b>−۱٬۵۰۰</b> تومان" in text
    assert "مبلغ قابل پرداخت: <b>۴۸٬۵۰۰</b> تومان" in text


def test_summary_has_no_discount_line_up_to_30_days(store):
    plan_id = _make_plan(store)
    state, _ = _start(plan_id)
    asyncio.run(bot.custom_config_volume(_text_message("10"), state))
    message = _text_message("30")
    asyncio.run(bot.custom_config_duration(message, state))
    text = message.sent[-1][0]
    assert "مبلغ قابل پرداخت: <b>۵۰٬۰۰۰</b> تومان" in text and "تخفیف" not in text


def test_ordering_again_with_another_size_replaces_the_unpaid_order(store):
    plan_id = _make_plan(store)
    _order(plan_id, 10, 30)
    _order(plan_id, 20, 90)
    connection = bot.get_db()
    rows = connection.execute("SELECT amount, duration_days, volume_gb, status FROM orders ORDER BY id").fetchall()
    connection.close()
    assert [r["status"] for r in rows] == ["cancelled", "pending_payment"]
    assert (rows[1]["amount"], rows[1]["duration_days"], rows[1]["volume_gb"]) == (94000, 90, 20.0)


def test_ordering_again_with_the_same_size_reuses_the_unpaid_order(store):
    plan_id = _make_plan(store)
    _order(plan_id, 10, 30)
    _order(plan_id, 10, 30)
    connection = bot.get_db()
    assert connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    connection.close()


def test_an_order_whose_receipt_is_under_review_is_not_replaced(store):
    plan_id = _make_plan(store)
    _order(plan_id, 10, 30)
    connection = bot.get_db()
    connection.execute("UPDATE orders SET status='pending_admin'")
    connection.commit()
    connection.close()
    _order(plan_id, 20, 90)
    connection = bot.get_db()
    rows = connection.execute("SELECT amount, volume_gb FROM orders ORDER BY id").fetchall()
    connection.close()
    assert [tuple(r) for r in rows] == [(50000, 10.0)]  # the reviewed order only


def test_a_second_order_is_refused_while_a_receipt_is_under_review(store):
    """One live order per plan: a reviewed receipt must be decided first, so two
    orders for one plan can never both be approved and provisioned."""
    plan_id = _make_plan(store)
    _order(plan_id, 10, 30)
    connection = bot.get_db()
    connection.execute("UPDATE orders SET status='pending_admin'")
    connection.commit()
    connection.close()
    state, _ = _start(plan_id)
    asyncio.run(bot.custom_config_volume(_text_message("20"), state))
    message = _text_message("90")
    asyncio.run(bot.custom_config_duration(message, state))
    assert "در حال بررسی" in message.sent[-1][0]
    assert state.state is None
    connection = bot.get_db()
    rows = connection.execute("SELECT amount, volume_gb, status FROM orders ORDER BY id").fetchall()
    connection.close()
    assert [tuple(r) for r in rows] == [(50000, 10.0, "pending_admin")]

    # once the admins decide, ordering is open again
    connection = bot.get_db()
    connection.execute("UPDATE orders SET status='rejected'")
    connection.commit()
    connection.close()
    state, _ = _start(plan_id)
    asyncio.run(bot.custom_config_volume(_text_message("20"), state))
    message = _text_message("90")
    asyncio.run(bot.custom_config_duration(message, state))
    assert "مبلغ قابل پرداخت: <b>۹۴٬۰۰۰</b> تومان" in message.sent[-1][0]


def test_a_plan_edited_midway_is_priced_with_its_current_rates(store):
    plan_id = _make_plan(store)
    state, _ = _start(plan_id)
    asyncio.run(bot.custom_config_volume(_text_message("10"), state))
    bot.update_custom_plan(
        plan_id, "حجم دلخواه", store.category_id,
        min_volume_gb=5, max_volume_gb=100, max_days=90, price_per_gb=8000, discount_percent=0,
    )
    asyncio.run(bot.custom_config_duration(_text_message("60"), state))
    connection = bot.get_db()
    assert connection.execute("SELECT amount FROM orders").fetchone()[0] == 80000
    connection.close()


# --- what every order screen shows ----------------------------------------------------------

def _buy(store, volume, days, user_id=7):
    plan_id = _make_plan(store)
    _order(plan_id, volume, days, user_id)
    connection = bot.get_db()
    order_id = connection.execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()[0]
    connection.close()
    return order_id


def test_order_helpers_report_the_bought_size_and_amount(store):
    order_id = _buy(store, 10, 60, user_id=42)
    order = bot.get_order(order_id)
    assert (order["duration_days"], order["volume_gb"], order["price"], order["amount"]) == (60, 10.0, 48500, 48500)
    context = bot._xui_order_context(order_id)
    assert (context["duration_days"], context["volume_gb"]) == (60, 10.0)


def test_card_screen_shows_the_bought_size_and_amount(store):
    order_id = _buy(store, 10, 60)
    card = _press(f"pay_card:{order_id}")
    asyncio.run(bot.pay_card_callback(card))
    text = card.message.sent[-1][0]
    assert "60" in text and "10.0 GB" in text and "48,500" in text
    assert "1 روز" not in text and "5.0 GB" not in text


def test_admin_receipt_shows_the_bought_size_and_amount(store):
    order_id = _buy(store, 10, 60)
    caption = bot.order_admin_caption(bot.get_order(order_id))
    assert "60" in caption and "10.0" in caption and "48,500" in caption
    assert "30 روز" not in caption and "1 روز" not in caption and "5.0" not in caption


def test_wallet_payment_provisions_exactly_what_was_bought(store, monkeypatch):
    order_id = _buy(store, 10, 60, user_id=42)
    provisioned = {}

    async def fake_provision(context, email, days, volume_gb, telegram_id):
        provisioned.update(days=days, volume_gb=volume_gb)
        return {"links": ["https://p.example/sub/a"], "sub_id": "a", "subscription_url": "https://p.example/sub/a", "email": email}

    sent = {}

    async def fake_send(telegram_id, title, links, product_name, duration_days, volume_gb, price=None):
        sent.update(duration_days=duration_days, volume_gb=volume_gb, price=price)

    monkeypatch.setattr(bot, "provision_xui_subscription", fake_provision)
    monkeypatch.setattr(bot, "send_subscription_to_user", fake_send)
    bot.save_user(type("U", (), {"id": 42, "username": "u", "first_name": "U"})())
    bot.adjust_balance(42, 100000, "topup", note="x")
    asyncio.run(bot.pay_wallet_callback(_press(f"pay_wallet:{order_id}", user_id=42)))
    assert provisioned == {"days": 60, "volume_gb": 10.0}
    assert sent == {"duration_days": 60, "volume_gb": 10.0, "price": 48500}
    assert bot.get_user(42)["balance"] == 100000 - 48500


def test_my_subscriptions_shows_the_bought_size(store):
    order_id = _buy(store, 10, 60)
    connection = bot.get_db()
    connection.execute("UPDATE orders SET status='approved' WHERE id=?", (order_id,))
    connection.commit()
    connection.close()
    rows = bot.get_user_approved_orders(7)
    assert [(r["duration_days"], r["volume_gb"], r["amount"]) for r in rows] == [(60, 10.0, 48500)]


# --- web panel -------------------------------------------------------------------------------

def test_products_page_has_the_add_custom_plan_button(client):
    html = client.get("/admin?section=products").text
    assert "href='/admin/custom-plan/new'" in html


def test_plan_form_has_exactly_the_requested_fields(client, store):
    html = client.get("/admin/custom-plan/new").text
    for field in ("name", "category_id", "min_volume_gb", "max_volume_gb", "max_days", "price_per_gb", "discount_percent"):
        assert f"name='{field}'" in html, field
    for gone in ("base_price", "price_per_day", "min_duration_days", "price_per_30_days"):
        assert f"name='{gone}'" not in html, gone


def test_plan_create_route(client, store):
    response = client.post(
        "/admin/custom-plan/new",
        data={
            "name": "حجم دلخواه", "category_id": str(store.category_id),
            "min_volume_gb": "5", "max_volume_gb": "100", "max_days": "90",
            "price_per_gb": "5000", "discount_percent": "3",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    plans = [p for p in bot.get_products() if p["kind"] == "custom"]
    assert len(plans) == 1
    assert (plans[0]["volume_gb"], plans[0]["max_volume_gb"], plans[0]["max_days"]) == (5, 100, 90)
    assert (plans[0]["price_per_gb"], plans[0]["extra_30d_discount_percent"]) == (5000, 3)


def test_plan_create_without_discount_percent_means_zero(client, store):
    client.post(
        "/admin/custom-plan/new",
        data={
            "name": "حجم دلخواه", "category_id": str(store.category_id),
            "min_volume_gb": "5", "max_volume_gb": "100", "max_days": "90", "price_per_gb": "5000",
        },
        follow_redirects=False,
    )
    plan = [p for p in bot.get_products() if p["kind"] == "custom"][0]
    assert plan["extra_30d_discount_percent"] == 0


def test_plan_create_rejects_bad_numbers_with_a_message(client, store):
    response = client.post(
        "/admin/custom-plan/new",
        data={
            "name": "x", "category_id": str(store.category_id),
            "min_volume_gb": "0", "max_volume_gb": "10", "max_days": "30", "price_per_gb": "5000",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "بزرگ‌تر از صفر" in response.text
    assert bot.get_products() == []


def test_products_table_shows_the_plan_ranges_and_per_gb_price(client, store):
    bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    _make_plan(store)
    html = client.get("/admin?section=products").text
    assert "حجم دلخواه" in html and "کانفیگ دلخواه" in html
    assert "۱ تا ۹۰ روز" in html
    assert "۵ تا ۱۰۰ گیگ" in html
    assert "هر گیگ ۵٬۰۰۰ تومان" in html
    assert "۱ ماهه" in html and "30 روز" in html and "10.0 GB" in html


def test_product_edit_form_has_no_plan_fields(client, store):
    product_id = bot.create_product("۱ ماهه", 30, 10, 50000, store.category_id)
    html = client.get(f"/admin/product/{product_id}/edit").text
    for gone in ("max_volume_gb", "price_per_gb", "discount_percent", "base_price"):
        assert f"name='{gone}'" not in html


def test_plan_edit_form_shows_the_plan_fields_with_their_values(client, store):
    plan_id = _make_plan(store)
    html = client.get(f"/admin/product/{plan_id}/edit").text
    assert "action='/admin/custom-plan/%d/edit'" % plan_id in html
    for field, value in (("min_volume_gb", "5.0"), ("max_volume_gb", "100.0"), ("max_days", "90"), ("price_per_gb", "5000.0"), ("discount_percent", "3.0")):
        assert f"name='{field}'" in html and f"value='{value}'" in html, field
    assert "name='base_price'" not in html


def test_plan_edit_route_saves(client, store):
    plan_id = _make_plan(store)
    response = client.post(
        f"/admin/custom-plan/{plan_id}/edit",
        data={
            "name": "حجم دلخواه", "category_id": str(store.category_id),
            "min_volume_gb": "10", "max_volume_gb": "200", "max_days": "180",
            "price_per_gb": "6000", "discount_percent": "2",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    plan = bot.get_product(plan_id)
    assert (plan["volume_gb"], plan["max_volume_gb"], plan["max_days"]) == (10, 200, 180)
    assert (plan["price_per_gb"], plan["extra_30d_discount_percent"], plan["price"]) == (6000, 2, 60000)


def test_plan_edit_route_shows_validation_messages(client, store):
    plan_id = _make_plan(store)
    response = client.post(
        f"/admin/custom-plan/{plan_id}/edit",
        data={
            "name": "حجم دلخواه", "category_id": str(store.category_id),
            "min_volume_gb": "10", "max_volume_gb": "5", "max_days": "30", "price_per_gb": "5000",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "کمتر از حداقل" in response.text
    assert bot.get_product(plan_id)["max_volume_gb"] == 100  # unchanged


def test_an_old_model_plan_is_flagged_in_the_panel_and_can_be_completed(client, store):
    plan_id = _legacy_plan(store)
    listing = client.get("/admin?section=products").text
    assert "طرح قدیمی" in listing and "نیاز به تکمیل" in listing

    form = client.get(f"/admin/product/{plan_id}/edit").text
    assert "name='max_volume_gb'" in form and "name='max_days'" in form
    assert "value=''" in form  # the fields the old model did not have are empty

    response = client.post(
        f"/admin/custom-plan/{plan_id}/edit",
        data={
            "name": "طرح قدیمی", "category_id": str(store.category_id),
            "min_volume_gb": "1", "max_volume_gb": "50", "max_days": "60",
            "price_per_gb": "5000", "discount_percent": "2",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert bot.custom_plan_is_complete(bot.get_product(plan_id))
    assert "نیاز به تکمیل" not in client.get("/admin?section=products").text


def test_plan_is_not_editable_through_the_product_route(client, store):
    plan_id = _make_plan(store)
    response = client.post(
        f"/admin/product/{plan_id}/edit",
        data={"name": "x", "duration_days": "30", "volume_gb": "5", "price": "1", "category_id": str(store.category_id)},
        follow_redirects=False,
    )
    assert response.status_code == 200 and "ویرایش انجام نشد" in response.text
    plan = bot.get_product(plan_id)
    assert (plan["name"], plan["kind"], plan["price"]) == ("حجم دلخواه", "custom", 25000)
