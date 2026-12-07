"""Buying from a PasarGuard panel must deliver the panel's own subscription link.

provision_xui_subscription() ended with build_subscription_url(context, sub_id),
which needs the panel's sample subscription template. PasarGuard panels never
have one (the panel returns each user's subscription_url), so the user was
created on the panel and THEN the function raised: an orphan panel user on
every purchase and trial, and no link for the customer.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import pytest

import bot

PG_SUB = "https://malaki.example:2087/sub/djMsNDE4NywxNzk2NjczNDA1.eL97"


def _pg_context(tmp_path, monkeypatch, name="pg.db"):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / name)
    bot.init_database()
    panel_id = bot.create_xui_panel("PG", "https://pg.example:2087", "pg_key_" + "0" * 36, None, panel_type="pasarguard")
    category_id = bot.create_category("tunnel", panel_id, [4])
    return bot.get_category_with_panel(category_id), category_id, panel_id


class Panel:
    """The PasarGuard calls a purchase makes, as recorded on the real panel."""

    created = []
    deleted = []

    def __init__(self, panel, transport=None):
        pass

    async def add_client(self, email, total_gb, duration_days, telegram_id, inbound_ids, start_after_first_use=False, sub_id=None):
        Panel.created.append(email)
        return {"success": True, "obj": {"id": 4187, "username": email, "subId": "tok", "subscription_url": PG_SUB}}

    async def get_client(self, email):
        return {"id": 4187, "username": email, "subId": "tok", "subscription_url": PG_SUB}

    async def get_client_sub_id(self, email):
        return "tok"

    async def delete_client(self, email):
        Panel.deleted.append(email)
        return {}


@pytest.fixture(autouse=True)
def _reset():
    Panel.created = []
    Panel.deleted = []


def test_pasarguard_purchase_returns_the_panel_subscription_link(tmp_path, monkeypatch):
    context, _, _ = _pg_context(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "PasarGuardClient", Panel)
    result = asyncio.run(bot.provision_xui_subscription(dict(context), "ali", 30, 10, 42))
    assert result["subscription_url"] == PG_SUB and result["links"] == [PG_SUB]
    assert result["email"] == "ali"
    assert Panel.created == ["ali"] and Panel.deleted == []


def test_pasarguard_trial_returns_the_panel_subscription_link(tmp_path, monkeypatch):
    context, category_id, _ = _pg_context(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "PasarGuardClient", Panel)
    result = asyncio.run(bot.create_xui_subscription(dict(context), "trial_1_ab12", 1, 1, 1))
    assert result["success"] is True and result["subscription_url"] == PG_SUB
    assert Panel.deleted == []


def test_failed_provision_after_creation_removes_the_panel_user(tmp_path, monkeypatch):
    """If anything fails after the panel created the user, the user must not be left behind."""
    context, _, _ = _pg_context(tmp_path, monkeypatch)

    class Broken(Panel):
        async def get_client(self, email):
            raise bot.XUIError("panel went away")

        async def add_client(self, *args, **kwargs):
            await super().add_client(*args, **kwargs)
            return {"success": True, "obj": {}}  # no sub id: forces the read-back, which fails

    monkeypatch.setattr(bot, "PasarGuardClient", Broken)
    with pytest.raises(bot.XUIError):
        asyncio.run(bot.provision_xui_subscription(dict(context), "ali", 30, 10, 42))
    assert Panel.created == ["ali"]
    assert Panel.deleted == ["ali"], "an orphan panel user was left behind"


def _press_pay_with_wallet(order_id, user_id=42):
    """Run the real handler behind the 'pay with wallet' button."""
    callback = type("C", (), {})()
    callback.data = f"pay_wallet:{order_id}"
    callback.from_user = type("U", (), {"id": user_id})()
    callback.message = type("M", (), {})()
    callback.alerts = []

    async def answer(text=None, show_alert=False):
        callback.alerts.append((text, show_alert))

    callback.answer = answer
    return callback


def test_wallet_purchase_through_the_handler_delivers_the_link_to_the_customer(tmp_path, monkeypatch):
    context, category_id, _ = _pg_context(tmp_path, monkeypatch)
    product_id = bot.create_product("30 روزه", 30, 10, 50000, category_id)
    monkeypatch.setattr(bot, "PasarGuardClient", Panel)
    sent = {}

    async def fake_send(telegram_id, title, links, product_name, duration_days, volume_gb, price=None):
        sent.update(telegram_id=telegram_id, title=title, links=links, product_name=product_name, duration_days=duration_days, volume_gb=volume_gb, price=price)

    monkeypatch.setattr(bot, "send_subscription_to_user", fake_send)
    bot.save_user(type("U", (), {"id": 42, "username": "ali", "first_name": "Ali"})())
    bot.adjust_balance(42, 100000, "topup", note="test")
    order, error = bot.create_order(telegram_id=42, product_id=product_id)
    assert error is None, error

    callback = _press_pay_with_wallet(order["id"])
    asyncio.run(bot.pay_wallet_callback(callback))

    assert sent == {"telegram_id": 42, "title": "پرداخت تأیید شد.", "links": [PG_SUB], "product_name": "30 روزه",
                    "duration_days": 30, "volume_gb": 10, "price": 50000}, "the customer must receive the panel link"
    assert callback.alerts == [("✅ اشتراک ساخته و تحویل شد.", False)]
    assert Panel.created == ["ali"] and Panel.deleted == []
    assert bot.get_user(42)["balance"] == 50000
    row = bot.get_order(order["id"])
    assert row["status"] == "approved" and row["subscription_url"] == PG_SUB and row["sub_id"] == "tok" and row["xui_email"] == "ali"


def test_customer_is_told_when_delivery_fails_after_a_successful_provision(tmp_path, monkeypatch):
    """Paid + provisioned, but Telegram refuses the message: the user must not be left in silence."""
    context, category_id, _ = _pg_context(tmp_path, monkeypatch)
    product_id = bot.create_product("30 روزه", 30, 10, 50000, category_id)
    monkeypatch.setattr(bot, "PasarGuardClient", Panel)

    async def broken_send(*args, **kwargs):
        raise RuntimeError("chat not found")

    monkeypatch.setattr(bot, "send_subscription_to_user", broken_send)
    bot.save_user(type("U", (), {"id": 42, "username": "ali", "first_name": "Ali"})())
    bot.adjust_balance(42, 100000, "topup", note="test")
    order, _ = bot.create_order(telegram_id=42, product_id=product_id)
    callback = _press_pay_with_wallet(order["id"])
    asyncio.run(bot.pay_wallet_callback(callback))  # must not raise out of the handler
    row = bot.get_order(order["id"])
    assert row["status"] == "approved" and row["subscription_url"] == PG_SUB, "the paid subscription stays valid"
    assert callback.alerts and "اشتراک‌های من" in callback.alerts[-1][0], callback.alerts
