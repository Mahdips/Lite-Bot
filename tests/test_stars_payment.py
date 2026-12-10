"""Telegram Stars payment: the third way to pay, next to card and crypto.

Telegram's rule for digital goods: the invoice currency must be XTR and the
price an INTEGER number of Stars. The shop prices are in toman, so the admin
sets a rate in the web panel (Stars per 1000 toman); the conversion rounds
HALF UP so the shop never loses half a Star on .5 rounding. The invoice is
sent with sendInvoice, the pre-checkout is approved, and the paid order goes
straight to provisioning exactly like a wallet payment. The admin sees the
charge id because refunds (refunded payments) are a real thing.
"""
import importlib
import sys
import types

import pytest


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("WEB_ONLY", "1")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    sys.modules.pop("bot", None)
    module = importlib.import_module("bot")
    module.init_database()
    yield module
    sys.modules.pop("bot", None)


# ---- the conversion and its guard rails ---------------------------------------------

def test_default_rate_is_two_stars_per_thousand_toman(store):
    assert store.stars_for_amount(50000) == 100


def test_the_admin_sets_the_rate_in_the_panel(store):
    store.set_bot_setting(store.STARS_RATE_SETTING, "3")
    assert store.stars_for_amount(50000) == 150


def test_a_broken_rate_falls_back_to_the_default(store):
    store.set_bot_setting(store.STARS_RATE_SETTING, "not a number")
    assert store.stars_for_amount(50000) == 100
    store.set_bot_setting(store.STARS_RATE_SETTING, "0")
    assert store.stars_for_amount(50000) == 100


def test_fractional_prices_round_half_up(store):
    # 12,000 toman at 2/1000 = 24 stars exactly
    assert store.stars_for_amount(12000) == 24
    # 11,110 toman -> 22.222 -> 22 stars (HALF UP rounds .222 down)
    assert store.stars_for_amount(11110) == 22
    # a true .5 rounds UP: 11,250 toman -> 22.5 -> 23
    assert store.stars_for_amount(11250) == 23


def test_small_prices_stay_payable(store):
    # 500 toman at 2/1000 = 1 star; never rounds down to zero
    assert store.stars_for_amount(500) == 1
    assert store.stars_for_amount(100) == 1


def test_an_order_price_must_be_at_least_one_star(store):
    assert store.stars_for_order({"amount": 0}) is None
    assert store.stars_for_order({"amount": 50}) == 1


# ---- the invoice text the customer reads --------------------------------------------

def test_the_stars_button_price_is_shown_on_the_pay_keyboard(store):
    plan_id = store.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    cat_id = store.create_category("VIP", plan_id, [1])
    prod_id = store.create_product("۱ ماهه", 30, 10, 50000, cat_id)
    order, error = store.create_order(7, prod_id)
    assert error is None
    keyboard = store.buy_payment_method_keyboard(order["id"], wallet_ok=False)
    texts = [b.text for row in keyboard.inline_keyboard for b in row]
    assert any("⭐" in t and "۱۰۰" in t for t in texts), texts
    assert any("💳" in t for t in texts), texts
    stars_buttons = [b for row in keyboard.inline_keyboard for b in row if b.callback_data.startswith("pay_stars:")]
    assert len(stars_buttons) == 1 and stars_buttons[0].callback_data == f"pay_stars:{order['id']}"


def test_the_web_panel_has_the_rate_field(store):
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    page = client.get("/admin?section=gateways").text
    assert "name='stars_rate'" in page


def test_saving_the_rate_from_the_panel_changes_the_customer_price(store):
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    client.post("/admin/gateways/stars", data={"stars_rate": "5"}, follow_redirects=False)
    assert store.stars_for_amount(50000) == 250


# ---- the payment flow ----------------------------------------------------------------

def test_pre_checkout_is_approved_for_a_live_order_and_rejected_for_a_dead_one(store):
    import asyncio

    plan_id = store.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    cat_id = store.create_category("VIP", plan_id, [1])
    prod_id = store.create_product("۱ ماهه", 30, 10, 50000, cat_id)
    order, _ = store.create_order(7, prod_id)

    class Recording:
        invoice_payload = f"order:{order['id']}"

        async def answer(self, ok, error_message=None):
            self.ok = ok
            self.error_message = error_message

    rec = Recording()
    ok = store.stars_pre_checkout_payload_ok(rec.invoice_payload)
    assert ok is True

    ok_dead = store.stars_pre_checkout_payload_ok("order:999999")
    assert ok_dead is False

    ok_wrong_shape = store.stars_pre_checkout_payload_ok("nonsense")
    assert ok_wrong_shape is False


def test_a_stars_payment_uses_the_wallet_flow_without_touching_the_wallet(store, monkeypatch):
    """After the customer pays in Stars, provisioning goes through the same
    pay_xui_order_with_wallet path as the wallet payment, but the customer's
    balance must NOT be deducted: Telegram already took the money."""
    import asyncio

    plan_id = store.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    cat_id = store.create_category("VIP", plan_id, [1])
    prod_id = store.create_product("۱ ماهه", 30, 10, 50000, cat_id)
    order, _ = store.create_order(7, prod_id)

    seen = {}

    async def fake_xui(order_id):
        seen["xui"] = order_id
        return {"success": True, "subscription_url": "https://sub.example/x"}

    monkeypatch.setattr(store, "pay_xui_order_with_wallet", fake_xui)
    store.save_user(types.SimpleNamespace(id=7, username="u", first_name="U"))

    asyncio.run(store.finalize_stars_payment(order["id"], 100, "charge-123"))
    assert seen.get("xui") == order["id"]
    user = store.get_user(7)
    assert float(user["balance"]) == 0.0

    row = store.get_order(order["id"])
    assert row["status"] != "pending_payment"
