"""The Telegram 'add panel' flow must work for both panel types.

Before this, the flow always asked for a sample subscription link and
refused 'ندارم', so a PasarGuard panel (which returns each user's own
subscription_url) could not be added from Telegram at all.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import pytest

import bot


class FakeState:
    """Minimal stand-in for aiogram's FSMContext."""

    def __init__(self):
        self.data = {}
        self.state = None

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_state(self, state):
        self.state = state

    async def clear(self):
        self.data = {}


class FakeMessage:
    def __init__(self, text):
        self.text = text
        self.sent = []
        self.deleted = False
        self.from_user = type("U", (), {"id": 1, "username": "boss", "first_name": "Boss"})()

    async def answer(self, text, **kwargs):
        self.sent.append((text, kwargs))

    async def delete(self):
        self.deleted = True


def _callback(data):
    callback = type("C", (), {})()
    callback.from_user = type("U", (), {"id": 1})()
    callback.message = FakeMessage("")
    callback.data = data
    callback.alert = (None, False)

    async def answer(text=None, show_alert=False):
        callback.alert = (text, show_alert)

    callback.answer = answer
    return callback


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "tg-panels.db")
    bot.init_database()
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())


@pytest.fixture
def client_calls(monkeypatch):
    """Replace both panel clients; record which one the flow constructed."""
    seen = []

    def make(name):
        class Fake:
            def __init__(self, panel, transport=None):
                seen.append(name)

            async def list_inbounds(self):
                return [{"id": 4, "remark": "tunnel", "protocol": "group", "port": "0 inbounds"}]

        return Fake

    monkeypatch.setattr(bot, "PasarGuardClient", make("PasarGuardClient"))
    monkeypatch.setattr(bot, "XUIClient", make("XUIClient"))
    return seen


def _add_panel(panel_type, url, token, subscription_url="SKIP"):
    """Drive the flow through the same handlers aiogram would call.

    Nothing is written into the FSM state by hand: every value is set by the
    handler that the admin's message would reach.
    """

    async def run():
        state = FakeState()
        await bot.xui_panel_type_callback(_callback(f"xui_panel_type:{panel_type}"), state)
        await bot.receive_panel_name(FakeMessage("PG"), state)
        url_message = FakeMessage(url)
        await bot.receive_panel_url(url_message, state)
        after_url = (state.state, url_message.sent[-1][0])
        if subscription_url != "SKIP":
            sub_message = FakeMessage(subscription_url)
            await bot.receive_panel_subscription_url(sub_message, state)
            after_url = (state.state, sub_message.sent[-1][0])
        key_message = FakeMessage(token)
        await bot.receive_panel_token(key_message, state)
        return state, after_url, key_message

    return asyncio.run(run())


def test_flow_asks_for_the_panel_type_first(db):
    state = FakeState()
    callback = _callback("xui_panel_add")
    asyncio.run(bot.xui_panel_add_callback(callback, state))
    text, kwargs = callback.message.sent[-1]
    assert state.state == bot.AdminStates.waiting_panel_type
    labels = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert "3x-ui" in labels and "PasarGuard" in labels
    assert "لغو" in " ".join(labels)


def test_pasarguard_flow_skips_the_subscription_url_step(db, client_calls):
    state, (after_url, prompt), key_message = _add_panel(
        "pasarguard", "https://portal.example:2087/", "pg_key_" + "0" * 8 + "-0000-4000-8000-000000000000")
    assert after_url == bot.AdminStates.waiting_panel_token
    assert "Subscription" not in prompt and "pg_key_" in prompt
    assert key_message.deleted is True, "the message holding the API key must be deleted"
    row = bot.get_xui_panel(1)
    assert (row["panel_type"], row["name"], row["base_url"], row["subscription_url"]) == (
        "pasarguard", "PG", "https://portal.example:2087", None)
    assert client_calls == ["PasarGuardClient"], "the connection test must use the PasarGuard client"
    assert "گروه" in key_message.sent[-1][0]  # the summary counts groups, not inbounds


def test_3xui_flow_asks_for_and_requires_the_subscription_url(db, client_calls):
    """'ندارم' must be refused for 3x-ui.

    The flow stops at that step (the key handler is not reachable), so no
    panel may be contacted or saved.
    """

    async def run():
        state = FakeState()
        await bot.xui_panel_type_callback(_callback("xui_panel_type:xui"), state)
        await bot.receive_panel_name(FakeMessage("PG"), state)
        await bot.receive_panel_url(FakeMessage("https://x.example/panel"), state)
        refused = FakeMessage("ندارم")
        await bot.receive_panel_subscription_url(refused, state)
        return state, refused

    state, refused = asyncio.run(run())
    assert state.state == bot.AdminStates.waiting_panel_subscription_url
    assert "panel_subscription_url" not in state.data
    assert "Subscription" in refused.sent[-1][0]
    assert client_calls == [], "no panel may be created without a subscription template"
    assert bot.get_all_xui_panels() == []


def test_3xui_flow_saves_the_panel_as_xui(db, client_calls):
    state, _, key_message = _add_panel("xui", "https://x.example/panel", "token12345", "https://sub.example/sub/OLD")
    row = bot.get_xui_panel(1)
    assert (row["panel_type"], row["subscription_url"]) == ("xui", "https://sub.example/sub/OLD")
    assert client_calls == ["XUIClient"]
    assert "inbound" in key_message.sent[-1][0]


def test_panel_type_choice_is_validated(db):
    state = FakeState()
    asyncio.run(bot.xui_panel_type_callback(_callback("xui_panel_type:pasarguard"), state))
    assert state.data["panel_type"] == "pasarguard" and state.state == bot.AdminStates.waiting_panel_name

    state = FakeState()
    callback = _callback("xui_panel_type:marzban")
    asyncio.run(bot.xui_panel_type_callback(callback, state))
    assert "panel_type" not in state.data and callback.alert[1] is True


def test_non_super_admin_cannot_choose_the_panel_type(db, monkeypatch):
    monkeypatch.setattr(bot, "ADMIN_IDS", {99})
    state = FakeState()
    callback = _callback("xui_panel_type:pasarguard")
    asyncio.run(bot.xui_panel_type_callback(callback, state))
    assert state.data == {} and callback.alert[1] is True


def test_group_picker_labels_groups_without_protocol_port():
    label = bot.xui_inbounds_keyboard([{"id": 4, "remark": "tunnel", "protocol": "group", "port": "0 inbounds"}]).inline_keyboard[0][0].text
    assert "tunnel" in label and "group" not in label and "inbounds" not in label


def test_inbound_picker_still_shows_protocol_and_port():
    label = bot.xui_inbounds_keyboard([{"id": 1, "remark": "vless-in", "protocol": "vless", "port": 443}]).inline_keyboard[0][0].text
    assert "vless:443" in label
