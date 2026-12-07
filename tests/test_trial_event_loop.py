"""Regression tests for the free-trial flow and the asyncio.run() trap.

claim_trial() -> create_xui_subscription() used asyncio.run() while being
awaited from the async aiogram handler, which raises
"RuntimeError: asyncio.run() cannot be called from a running event loop".
It was only reachable as a fallback, but it would break any future caller.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("REQUIRED_CHANNEL", "")

import asyncio

import bot


def _seed(db_path):
    bot.DATABASE_FILE = db_path
    bot.init_database()
    panel_id = bot.create_xui_panel("panel", "https://panel.example", "token", "https://sub.example/sub/{sub_id}")
    category_id = bot.create_category("trial-cat", panel_id, [1])
    bot.save_trial_settings(category_id, 1, 1)


class FakeClient:
    """Stands in for XUIClient so the test never touches the network."""

    def __init__(self, panel, transport=None):
        pass

    async def add_client(self, **kwargs):
        return {"success": True, "obj": {"subId": "sub-trial-1"}}

    async def get_client(self, email):
        return {"subId": "sub-trial-1"}

    async def get_client_sub_id(self, email):
        return "sub-trial-1"


def test_claim_trial_works_inside_running_loop(tmp_path, monkeypatch):
    """claim_trial() is async and must not call asyncio.run() itself."""
    _seed(tmp_path / "trial.db")
    monkeypatch.setattr(bot, "XUIClient", FakeClient)

    async def run():
        return await bot.claim_trial(777)

    result = asyncio.run(run())
    assert result["success"] is True, result
    assert result["subscription_url"] == "https://sub.example/sub/sub-trial-1"
    assert bot.has_claimed_trial(777)


def test_no_asyncio_run_left_inside_async_code_paths():
    """asyncio.run() may only appear at the program entry point."""
    import pathlib
    import re

    source = pathlib.Path(bot.__file__).read_text(encoding="utf-8")
    code_only = re.sub(r'""".*?"""', "", source, flags=re.S)  # ignore docstrings
    offenders = [
        line.strip() for line in code_only.splitlines()
        if re.search(r"^\s*(return\s+|await\s+)?asyncio\.run\(", line) and "asyncio.run(main())" not in line
    ]
    assert offenders == [], offenders


def test_free_trial_handler_delivers_a_subscription(tmp_path, monkeypatch):
    """The real handler path: pressing the free-trial button sends the link."""
    _seed(tmp_path / "trial-handler.db")
    monkeypatch.setattr(bot, "XUIClient", FakeClient)
    sent = {}

    async def fake_send_subscription_to_user(telegram_id, title, links, product_name, duration_days, volume_gb, price=None):
        sent.update(telegram_id=telegram_id, title=title, links=links, product_name=product_name)

    monkeypatch.setattr(bot, "send_subscription_to_user", fake_send_subscription_to_user)

    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 778, "username": "u", "first_name": "U"})()
    message.text = "🎁 تست رایگان"

    async def fake_answer(text, **kwargs):
        sent["fallback"] = text

    message.answer = fake_answer

    asyncio.run(bot.free_trial_handler(message))
    assert sent.get("telegram_id") == 778, sent
    assert sent["links"] == ["https://sub.example/sub/sub-trial-1"]
    assert "fallback" not in sent
    assert bot.has_claimed_trial(778)
