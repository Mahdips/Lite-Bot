"""The free trial must be atomic and must not steal another client's name.

Three problems, all reproduced:
- The claim row was saved BEFORE the link was sent; if the send failed the
  user was told "already claimed" on every retry and the panel user was
  orphaned.
- Two taps racing both passed has_claimed_trial() and both provisioned.
- The trial client was named after the Telegram username, checked only
  against local orders - a name that can already exist on the panel.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import pytest

import bot

SUB = "https://sub.example/sub/tok"


class Panel:
    created = []
    deleted = []

    def __init__(self, panel, transport=None):
        pass

    async def add_client(self, email, **kwargs):
        Panel.created.append(email)
        return {"success": True, "obj": {"subId": "tok", "subscription_url": SUB}}

    async def get_client(self, email):
        return {"subId": "tok", "subscription_url": SUB}

    async def get_client_sub_id(self, email):
        return "tok"

    async def delete_client(self, email):
        Panel.deleted.append(email)
        return {}


@pytest.fixture(autouse=True)
def reset_panel():
    Panel.created = []
    Panel.deleted = []


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "trial.db")
    bot.init_database()
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    panel_id = bot.create_xui_panel("P", "https://p.example", "token12345", "https://sub.example/sub/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    bot.save_trial_settings(category_id, 1, 1)
    monkeypatch.setattr(bot, "PasarGuardClient", Panel)
    monkeypatch.setattr(bot, "XUIClient", Panel)
    return type("Shop", (), {"panel_id": panel_id, "category_id": category_id})


def _message(user_id):
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": user_id, "username": "ali", "first_name": "Ali"})()
    message.text = "🎁 تست رایگان"
    message.sent = []

    async def answer(text, **kwargs):
        message.sent.append((text, kwargs))

    message.answer = answer
    return message


def test_trial_claim_is_saved_only_after_a_successful_send(shop, monkeypatch):
    monkeypatch.setattr(bot, "send_subscription_to_user", _failing_send)
    message = _message(7)
    asyncio.run(bot.free_trial_handler(message))
    assert bot.has_claimed_trial(7) is False, "a failed delivery must not burn the trial"
    assert Panel.deleted == Panel.created, "the panel user was left behind"
    assert any("ممکن نشد" in text for text, _ in message.sent), message.sent


def _failing_send(*args, **kwargs):
    raise RuntimeError("chat not found")


def test_trial_delivers_and_saves_on_success(shop, monkeypatch):
    sent = {}

    async def ok_send(telegram_id, title, links, product_name, duration_days, volume_gb, price=None):
        sent.update(telegram_id=telegram_id, links=links)

    monkeypatch.setattr(bot, "send_subscription_to_user", ok_send)
    message = _message(8)
    asyncio.run(bot.free_trial_handler(message))
    assert sent["links"] == [SUB]
    assert bot.has_claimed_trial(8) is True
    claim = bot.get_user_trial_claim(8)
    assert claim["config"] == SUB


def test_concurrent_taps_provision_only_one_trial(shop, monkeypatch):
    async def ok_send(*args, **kwargs):
        pass

    monkeypatch.setattr(bot, "send_subscription_to_user", ok_send)

    async def two_taps():
        # Interleave at the FSM handler level the way two messages race in one loop.
        m1, m2 = _message(9), _message(9)
        t1 = asyncio.create_task(bot.free_trial_handler(m1))
        t2 = asyncio.create_task(bot.free_trial_handler(m2))
        await asyncio.gather(t1, t2)

    asyncio.run(two_taps())
    assert len(Panel.created) == 1, f"two panel users for one trial: {Panel.created}"


def test_trial_username_does_not_depend_on_the_telegram_username(shop, monkeypatch):
    async def ok_send(*args, **kwargs):
        pass

    monkeypatch.setattr(bot, "send_subscription_to_user", ok_send)
    asyncio.run(bot.free_trial_handler(_message(10)))
    assert Panel.created and all(name.startswith("trial_") for name in Panel.created), Panel.created
