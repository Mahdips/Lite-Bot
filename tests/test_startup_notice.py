"""Startup message to the admins: right text per platform, sent once on containers.

Railway redeploys (and restarts) the container on every variable change. A
"installation succeeded" message on each of those would land in the admin's
Telegram over and over, and its "sudo litebot-menu" line names a tool that
does not exist there.
"""
import asyncio
import importlib
import sys
import types

import pytest


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("WEB_ONLY", "1")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    sys.modules.pop("bot", None)
    module = importlib.import_module("bot")
    module.init_database()
    yield module
    sys.modules.pop("bot", None)


def _run(coro):
    return asyncio.run(coro)


def test_server_text_names_the_terminal_menu(store):
    text = store.startup_message_text("Liteshop_bot", "http://1.2.3.4:8090/admin", container=False)
    assert "@Liteshop_bot" in text
    assert "http://1.2.3.4:8090/admin" in text
    assert "sudo litebot-menu" in text


def test_container_text_does_not_mention_the_terminal_menu(store):
    text = store.startup_message_text("Liteshop_bot", "https://lite.up.railway.app/admin", container=True)
    assert "https://lite.up.railway.app/admin" in text
    assert "litebot-menu" not in text and "sudo" not in text
    assert "نصب و راه‌اندازی" in text


def test_the_panel_address_is_html_escaped(store):
    text = store.startup_message_text("bot", "https://x/admin?a=<b>&c=1", container=True)
    assert "<b>" not in text.split("آدرس وب‌پنل")[1].split("\n")[0].replace("<code>", "").replace("</code>", "")
    assert "&lt;b&gt;" in text


def test_first_start_flag_round_trips(store):
    assert store.startup_notice_already_sent() is False
    store.mark_startup_notice_sent()
    assert store.startup_notice_already_sent() is True


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def get_me(self):
        return types.SimpleNamespace(username="Liteshop_bot")

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


def test_on_a_container_the_notice_goes_out_only_on_the_first_start(store, monkeypatch):
    monkeypatch.setattr(store, "IS_CONTAINER_PLATFORM", True)
    monkeypatch.setattr(store, "detect_panel_address", lambda: "https://lite.up.railway.app/admin")
    monkeypatch.setattr(store, "admin_ids_for_notifications", lambda: [7])

    bot = _FakeBot()
    assert _run(store.notify_admins_startup(bot)) is True
    assert [chat for chat, _ in bot.sent] == [7]

    bot = _FakeBot()
    assert _run(store.notify_admins_startup(bot)) is False
    assert bot.sent == []


def test_on_a_server_the_notice_goes_out_on_every_start(store, monkeypatch):
    """A server boots rarely; each boot is worth a message (the IP can change)."""
    monkeypatch.setattr(store, "IS_CONTAINER_PLATFORM", False)
    monkeypatch.setattr(store, "detect_panel_address", lambda: "http://1.2.3.4:8090/admin")
    monkeypatch.setattr(store, "admin_ids_for_notifications", lambda: [7])

    for _ in range(2):
        bot = _FakeBot()
        assert _run(store.notify_admins_startup(bot)) is True
        assert [chat for chat, _ in bot.sent] == [7]
