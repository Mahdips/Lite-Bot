"""An unreviewed receipt must not be auto-approved by default.

AUTO_APPROVE_MINUTES drives two different things: the payment window of an
abandoned order (status pending_payment), and the auto-approval of an order
whose receipt nobody has reviewed (status pending_admin). The second one
means that anyone who sends any photo gets a free subscription once the
timer runs out. Reproduced: a fake receipt left alone for 31 minutes ended
as an approved order with a client created on the panel.

Auto-approval stays available as an explicit opt-in (AUTO_APPROVE_UNREVIEWED=1).
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio
import datetime

import pytest

import bot


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "shop.db")
    bot.init_database()
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    panel_id = bot.create_xui_panel("P", "https://p.example", "token12345", "https://sub.example/sub/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    product_id = bot.create_product("30d", 30, 10, 50000, category_id)
    bot.save_user(type("U", (), {"id": 7, "username": "buyer", "first_name": "B"})())
    created = []

    class FakeClient:
        def __init__(self, panel, transport=None):
            pass

        async def add_client(self, **kwargs):
            created.append(kwargs["email"])
            return {"success": True, "obj": {"subId": "s1"}}

        async def get_client(self, email):
            return {"subId": "s1"}

        async def get_client_sub_id(self, email):
            return "s1"

    monkeypatch.setattr(bot, "XUIClient", FakeClient)

    class FakeBot:
        async def send_message(self, *args, **kwargs):
            pass

        async def send_photo(self, *args, **kwargs):
            pass

    monkeypatch.setattr(bot, "bot", FakeBot())

    async def fake_send(*args, **kwargs):
        pass

    monkeypatch.setattr(bot, "send_product_to_user", fake_send)

    def order_waiting_for_review(telegram_id=7):
        order, error = bot.create_order(telegram_id, product_id)
        assert error is None, error
        assert bot.update_order_proof(order["id"], "photo", proof_file_id="ANY-PHOTO")
        # the deadline has passed
        past = (datetime.datetime.now() - datetime.timedelta(minutes=1)).isoformat(timespec="seconds")
        connection = bot.get_db()
        connection.execute("UPDATE orders SET expires_at = ? WHERE id = ?", (past, order["id"]))
        connection.commit()
        connection.close()
        return order["id"]

    def run_worker_once():
        async def run():
            task = asyncio.create_task(bot.auto_approve_worker())
            await asyncio.sleep(0.6)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(run())

    return type("Shop", (), {"created": created, "order_waiting_for_review": staticmethod(order_waiting_for_review), "run_worker_once": staticmethod(run_worker_once), "product_id": product_id})


def test_unreviewed_receipt_is_not_approved_by_default(shop, monkeypatch):
    monkeypatch.setattr(bot, "AUTO_APPROVE_UNREVIEWED", False)
    order_id = shop.order_waiting_for_review()
    shop.run_worker_once()
    assert bot.get_order(order_id)["status"] == "pending_admin"
    assert shop.created == [], "a client was created on the panel without any payment check"


def test_unreviewed_topup_is_not_credited_by_default(shop, monkeypatch):
    monkeypatch.setattr(bot, "AUTO_APPROVE_UNREVIEWED", False)
    topup = bot.create_topup_request(7, 100000)
    assert topup is not None and topup["status"] == "pending_payment"
    topup_id = topup["id"]
    bot.update_topup_proof(topup_id, "photo", proof_file_id="ANY-PHOTO")
    past = (datetime.datetime.now() - datetime.timedelta(minutes=1)).isoformat(timespec="seconds")
    connection = bot.get_db()
    connection.execute("UPDATE topup_requests SET expires_at = ? WHERE id = ?", (past, topup_id))
    connection.commit()
    connection.close()
    shop.run_worker_once()
    assert bot.get_topup(topup_id)["status"] != "approved"
    assert bot.get_user(7)["balance"] == 0


def test_opt_in_restores_auto_approval(shop, monkeypatch):
    monkeypatch.setattr(bot, "AUTO_APPROVE_UNREVIEWED", True)
    order_id = shop.order_waiting_for_review()
    shop.run_worker_once()
    assert bot.get_order(order_id)["status"] == "approved"
    assert shop.created == ["buyer"]


def test_abandoned_unpaid_orders_are_never_auto_approved(shop, monkeypatch):
    """An order that never sent a receipt must not reach the auto-approve worker."""
    monkeypatch.setattr(bot, "AUTO_APPROVE_UNREVIEWED", True)  # even with the opt-in on
    order, error = bot.create_order(7, shop.product_id)
    assert error is None, error
    past = (datetime.datetime.now() - datetime.timedelta(minutes=1)).isoformat(timespec="seconds")
    connection = bot.get_db()
    connection.execute("UPDATE orders SET expires_at = ? WHERE id = ?", (past, order["id"]))
    connection.commit()
    connection.close()
    assert bot.get_order(order["id"])["status"] == "pending_payment"
    shop.run_worker_once()
    assert bot.get_order(order["id"])["status"] == "pending_payment"
    assert shop.created == []
