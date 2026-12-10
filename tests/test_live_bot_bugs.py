"""Two bugs reported from the live Railway bot.

1. Card-to-card after picking a fixed product answered
   "این سفارش متعلق به شما نیست" (this order is not yours).
   buy_product_callback passed callback.message to buy_product_by_id, which
   reads message.from_user.id. In a callback query, message is the message
   the BOT sent, so message.from_user is the bot: the order was stored under
   the bot's own id and every later step failed the ownership check.

2. The "add PasarGuard panel" form hid and disabled the subscription link
   field (it was marked 3x-ui only), so the admin could not fill it in.
"""
import asyncio
import importlib
import json
import re
import sys

import pytest
from aiogram.types import Update


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "6680008324")
    monkeypatch.setenv("WEB_ONLY", "1")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("CARD_NUMBER", "6037999999999999")
    monkeypatch.setenv("CARD_OWNER", "Ali")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    sys.modules.pop("bot", None)
    module = importlib.import_module("bot")
    module.init_database()
    yield module
    sys.modules.pop("bot", None)


CUSTOMER = 6680008324
BOT_ID = 9053213207


def _catalogue(store):
    panel_id = store.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = store.create_category("VIP", panel_id, [1])
    return store.create_product("10 گیگ یکماهه", 30, 10, 42000, category_id)


class _Shop:
    """Drives the real dispatcher with Telegram-shaped updates."""

    def __init__(self, store, monkeypatch):
        self.store = store
        self.sent = []
        self.alerts = []

        async def fake_answer(message_self, text=None, **kwargs):
            self.sent.append((message_self.chat.id, text, kwargs))

        async def fake_callback_answer(callback_self, text=None, show_alert=False, **kwargs):
            self.alerts.append(text)

        import aiogram.types.message as aiogram_message
        from aiogram.types import CallbackQuery

        monkeypatch.setattr(aiogram_message.Message, "answer", fake_answer)
        monkeypatch.setattr(CallbackQuery, "answer", fake_callback_answer)

    def _callback(self, data):
        return Update.model_validate_json(json.dumps({"update_id": 1, "callback_query": {
            "id": "1", "from": {"id": CUSTOMER, "is_bot": False, "first_name": "Mahdi"},
            "chat_instance": "1", "data": data,
            "message": {"message_id": 55, "date": 1765400000,
                        "from": {"id": BOT_ID, "is_bot": True, "first_name": "Shop", "username": "shop_bot"},
                        "chat": {"id": CUSTOMER, "type": "private"}, "text": "shop"}}}))

    def press(self, data):
        asyncio.run(self.store.dp.feed_update(self.store.bot, self._callback(data)))

    def texts(self):
        return [t for _, t, _ in self.sent if isinstance(t, str)]

    def buttons(self):
        for _, _, kwargs in reversed(self.sent):
            markup = kwargs.get("reply_markup")
            if markup is not None and hasattr(markup, "inline_keyboard"):
                return [b.callback_data for row in markup.inline_keyboard for b in row]
        return []


@pytest.fixture()
def shop(store, monkeypatch):
    return _Shop(store, monkeypatch)


def _orders(store):
    connection = store.get_db()
    try:
        return [dict(row) for row in connection.execute("select id, telegram_id, product_id, amount from orders")]
    finally:
        connection.close()


def test_a_product_press_stores_the_order_under_the_customer(store, shop):
    product_id = _catalogue(store)
    shop.press(f"buy:{product_id}")
    orders = _orders(store)
    assert len(orders) == 1
    assert orders[0]["telegram_id"] == CUSTOMER, "the order must belong to the customer who pressed, not to the bot"
    assert orders[0]["telegram_id"] != BOT_ID


def test_card_to_card_then_shows_the_card(store, shop):
    product_id = _catalogue(store)
    shop.press(f"buy:{product_id}")
    order_id = _orders(store)[0]["id"]
    shop.press(f"pay_card:{order_id}")
    assert "این سفارش متعلق به شما نیست." not in shop.alerts, shop.alerts
    assert any("6037999999999999" in text for text in shop.texts()), shop.texts()


def test_another_customer_still_cannot_open_someone_elses_order(store, shop):
    """The ownership check itself must keep working: only the identity source changed."""
    product_id = _catalogue(store)
    shop.press(f"buy:{product_id}")
    order_id = _orders(store)[0]["id"]
    store.get_db().execute("update orders set telegram_id=? where id=?", (CUSTOMER + 1, order_id)).connection.commit()
    shop.press(f"pay_card:{order_id}")
    assert "این سفارش متعلق به شما نیست." in shop.alerts


def test_wallet_payment_also_sees_the_customer_as_owner(store, shop):
    product_id = _catalogue(store)
    shop.press(f"buy:{product_id}")
    order_id = _orders(store)[0]["id"]
    shop.press(f"pay_wallet:{order_id}")
    assert "این سفارش متعلق به شما نیست." not in shop.alerts, shop.alerts


# --- admin buttons reached through the real dispatcher ---------------------

def test_product_report_button_answers_the_admin(store, shop):
    """'گزارش محصولات' used to do nothing: the helper checked is_admin() on
    callback.message.from_user, which is the bot, and returned silently."""
    _catalogue(store)
    shop.press("product_report")
    assert any("گزارش محصولات" in text for text in shop.texts()), shop.texts()


def test_add_stock_button_answers_the_admin(store, shop):
    """'افزودن موجودی' had the same silent return."""
    _catalogue(store)
    shop.press("product_stock")
    assert any("محصول موردنظر را انتخاب کن" in text for text in shop.texts()), shop.texts()


def test_create_product_button_answers_the_admin(store, shop):
    _catalogue(store)
    shop.press("product_create")
    assert shop.texts(), "the admin got no reply at all"


def test_admin_buttons_refuse_a_non_admin(store, shop):
    from aiogram.types import User

    _catalogue(store)
    stranger = CUSTOMER + 5
    store.save_user(User(id=stranger, is_bot=False, first_name="S"))
    as_customer = shop._callback

    def as_stranger(data):
        update = as_customer(data)
        # pydantic models are frozen: rebuild the update with the stranger as sender
        raw = json.loads(update.model_dump_json(by_alias=True))
        raw["callback_query"]["from"] = {"id": stranger, "is_bot": False, "first_name": "S"}
        return Update.model_validate_json(json.dumps(raw))

    shop._callback = as_stranger
    for data in ("product_report", "product_stock", "product_create"):
        shop.alerts.clear(); shop.sent.clear()
        shop.press(data)
        assert not any("گزارش محصولات" in t or "محصول موردنظر را انتخاب کن" in t for t in shop.texts()), (data, shop.texts())
        assert not shop.texts(), (data, shop.texts())


# --- the panel form --------------------------------------------------------

def _panel_form_html(store):
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    return client.get("/admin/panel/new").text


def _field_tag(html, field_name):
    """The opening tag of the <div class='field'> that holds name=field_name."""
    position = html.find(f"name='{field_name}'")
    assert position != -1, field_name
    start = html.rfind("<div class='field'", 0, position)
    end = html.find(">", start)
    return html[start:end]


def test_pasarguard_form_shows_the_subscription_link_field(store):
    html = _panel_form_html(store)
    tag = _field_tag(html, "subscription_url")
    assert "data-for='xui'" not in tag, "the subscription link must not be the 3x-ui-only field"


def test_pasarguard_form_saves_the_subscription_link(store):
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    response = client.post("/admin/panel/new", data={
        "panel_type": "pasarguard", "name": "PG", "base_url": "https://pg.example:2087",
        "api_token": "pg_" + "key_" + "0" * 8 + "-0000-0000-0000-" + "0" * 12,  # dummy, built at runtime
        "subscription_url": "https://sub.pg.example/sub/",
    }, follow_redirects=False)
    assert response.status_code == 303
    connection = store.get_db()
    try:
        row = connection.execute("select subscription_url, panel_type from xui_panels where name='PG'").fetchone()
    finally:
        connection.close()
    assert row["panel_type"] == "pasarguard"
    assert row["subscription_url"] == "https://sub.pg.example/sub/"
