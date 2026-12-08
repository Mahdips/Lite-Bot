"""Admin notifications must reach every admin, not just the ones in .env.

Admins added through the bot (🛡 ادمین‌ها) pass is_admin() but every
notification looped over ADMIN_IDS only, so they never saw receipts,
top-ups, or backups and could not do their job.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import pytest

import bot


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "notify.db")
    bot.init_database()
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    monkeypatch.setattr(bot, "_extra_admin_ids_cache", {55})
    sent = {}

    class FakeBot:
        async def send_message(self, chat_id, text=None, **kwargs):
            sent.setdefault(chat_id, []).append(text)

        async def send_photo(self, chat_id, *args, **kwargs):
            sent.setdefault(chat_id, []).append("photo")

        async def send_document(self, chat_id, *args, **kwargs):
            sent.setdefault(chat_id, []).append("document")

    monkeypatch.setattr(bot, "bot", FakeBot())
    return sent


def test_notify_admins_reaches_env_and_extra_admins(shop):
    asyncio.run(bot.notify_admins("hello"))
    assert set(shop) == {1, 55}, shop


def test_one_admin_failing_does_not_block_the_others(shop, monkeypatch):
    class Broken:
        async def send_message(self, chat_id, text=None, **kwargs):
            if chat_id == 1:
                raise RuntimeError("blocked bot")
            shop.setdefault(chat_id, []).append(text)

    monkeypatch.setattr(bot, "bot", Broken())
    asyncio.run(bot.notify_admins("hello"))
    assert 55 in shop and 1 not in shop


def test_order_receipt_reaches_the_extra_admin(shop, monkeypatch):
    panel_id = bot.create_xui_panel("P", "https://p.example", "token12345", "https://sub.example/sub/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    product_id = bot.create_product("30d", 30, 10, 50000, category_id)
    bot.save_user(type("U", (), {"id": 7, "username": "buyer", "first_name": "B"})())
    order, error = bot.create_order(7, product_id)
    assert error is None, error
    bot.update_order_proof(order["id"], "text", proof_text="paid from card")
    shop.clear()
    asyncio.run(bot.send_order_to_admins(order["id"]))
    assert set(shop) == {1, 55}, "the receipt must reach both admins"


def test_backup_notice_reaches_the_extra_admin(shop):
    shop.clear()
    asyncio.run(bot.send_backup_to_admins("backup done"))
    assert set(shop) == {1, 55}
