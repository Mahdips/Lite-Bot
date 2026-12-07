"""Start-up must fail loudly when the web panel cannot start.

uvicorn raises SystemExit from inside its own task when the port is taken.
main() never looked at that task, printed 'Bot started...' and went on to
poll Telegram while the web panel was down.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio
import socket

import pytest

import bot


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_main_exits_when_the_web_port_is_already_taken(tmp_path, monkeypatch):
    port = _free_port()
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "main.db")
    monkeypatch.setattr(bot, "bot", object())  # not None: polling must be reachable
    monkeypatch.setenv("WEB_WITH_BOT", "1")
    monkeypatch.setenv("WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("WEB_PORT", str(port))
    polling = []

    async def fake_set_bot_commands(_bot):
        polling.append("commands")

    async def fake_delete_webhook(_bot, attempts=3, base_delay=2.0):
        polling.append("webhook")
        return True

    class FakeDispatcher:
        async def start_polling(self, _bot):
            polling.append("polling")

    monkeypatch.setattr(bot, "set_bot_commands", fake_set_bot_commands)
    monkeypatch.setattr(bot, "delete_webhook_with_retry", fake_delete_webhook)
    monkeypatch.setattr(bot, "dp", FakeDispatcher())

    async def run():
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)
        try:
            with pytest.raises(RuntimeError, match="بالا نیامد") as failure:
                await asyncio.wait_for(bot.main(), 15)
        finally:
            blocker.close()
        return str(failure.value)

    message = asyncio.run(run())
    assert str(port) in message, message
    assert "WEB_PORT" in message  # tells the admin how to fix it
    assert "polling" not in polling, "the bot must not start polling without its web panel"
