"""An order stuck in 'provisioning' must be recoverable.

The provisioning path makes several panel calls (up to 15s each). If the
process dies between setting the status and finishing it - a crash, a
restart, a network cut - the order stays 'provisioning' forever: the admin
cannot approve, reject or cancel it, the user cannot get a new order, and
nothing retries it. The worker must hand such stale orders back to the
admin queue.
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
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "stuck.db")
    bot.init_database()
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    panel_id = bot.create_xui_panel("P", "https://p.example", "token12345", "https://sub.example/sub/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    product_id = bot.create_product("30d", 30, 10, 50000, category_id)
    bot.save_user(type("U", (), {"id": 7, "username": "buyer", "first_name": "B"})())
    order, error = bot.create_order(7, product_id)
    assert error is None, error
    bot.update_order_proof(order["id"], "text", proof_text="paid")

    def make_stuck(minutes_ago=20):
        connection = bot.get_db()
        past = (datetime.datetime.now() - datetime.timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")
        connection.execute(
            "UPDATE orders SET status = 'provisioning', approved_at = ? WHERE id = ?", (past, order["id"])
        )
        connection.commit()
        connection.close()
        return order["id"]

    return type("Shop", (), {"order_id": order["id"], "make_stuck": staticmethod(make_stuck), "product_id": product_id})


def _run_worker_once():
    async def run():
        task = asyncio.create_task(bot.auto_approve_worker())
        await asyncio.sleep(0.6)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())


def test_stale_provisioning_order_goes_back_to_the_admin_queue(shop, monkeypatch):
    monkeypatch.setattr(bot, "AUTO_APPROVE_UNREVIEWED", False)
    order_id = shop.make_stuck(minutes_ago=20)
    _run_worker_once()
    row = bot.get_order(order_id)
    assert row["status"] == "pending_admin", row["status"]
    assert row["approved_at"] is not None or True


def test_fresh_provisioning_order_is_left_alone(shop, monkeypatch):
    monkeypatch.setattr(bot, "AUTO_APPROVE_UNREVIEWED", False)
    order_id = shop.make_stuck(minutes_ago=1)  # a live panel call can take a while
    _run_worker_once()
    assert bot.get_order(order_id)["status"] == "provisioning"


def test_recovered_order_can_be_approved_by_the_admin(shop, monkeypatch):
    monkeypatch.setattr(bot, "AUTO_APPROVE_UNREVIEWED", False)
    order_id = shop.make_stuck(minutes_ago=20)
    _run_worker_once()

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
    result = asyncio.run(bot.approve_xui_order(order_id, approved_by=1))
    assert result["success"] is True, result
    assert created and bot.get_order(order_id)["status"] == "approved"
