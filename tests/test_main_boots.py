"""main() really runs end to end: every start-up call resolves.

The unit tests for notify_admins_startup() call it directly, so they cannot
see how main() CALLS it. A wrong call there kills the bot at start-up on
every platform while the whole suite stays green (this happened once: the
bot was down for 20 minutes with 342 passing tests). This test boots the
real main() against a fake Telegram and lets it reach polling.
"""
import asyncio
import importlib
import sys

import pytest


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("WEB_ONLY", "0")
    monkeypatch.setenv("WEB_WITH_BOT", "1")
    monkeypatch.setenv("WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("WEB_PORT", "8231")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    monkeypatch.delenv("TELEGRAM_PROXY", raising=False)
    sys.modules.pop("bot", None)
    module = importlib.import_module("bot")
    module.init_database()
    yield module
    sys.modules.pop("bot", None)


def test_main_reaches_polling_and_hands_the_bot_to_the_startup_notice(store, monkeypatch):
    calls = []

    async def recording_notice(bot_instance):
        calls.append(bot_instance)

    class FakeDispatcher:
        async def start_polling(self, bot_instance, **kwargs):
            calls.append("polling")
            await asyncio.sleep(0.3)  # let the create_task'd notice run before main() unwinds

    async def no_webhook(bot_instance, attempts=3, base_delay=2):
        return True

    monkeypatch.setattr(store, "bot", object())
    monkeypatch.setattr(store, "dp", FakeDispatcher())
    monkeypatch.setattr(store, "delete_webhook_with_retry", no_webhook)
    monkeypatch.setattr(store, "notify_admins_startup", recording_notice)

    asyncio.run(asyncio.wait_for(store.main(), timeout=30))

    # polling started, and main() passed its live Bot object to the notice
    assert "polling" in calls
    assert store.bot in calls, "main() must hand its Bot object to notify_admins_startup"
