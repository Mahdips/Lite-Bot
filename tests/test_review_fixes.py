"""Small correctness fixes from the review: dead buttons, swallowed cancel,
timezone expiry, unbounded lists.

#10  PasarGuard returns ISO expiries with 'Z'/'+'00:00'. get_traffic treated
     every parse problem as 'never expires', so an expiring subscription
     could show 'بدون انقضا'.
#11  '📊 گزارش محصولات' exists in no keyboard, and its callback path called
     the handler for a *text* message, where from_user is the bot.
#12  '❌ لغو' was accepted as product data in the edit states.
#13  '🧩 چیدمان دکمه‌ها' had no handler at all.
#20  users_list_keyboard loaded every user for every page.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio
import json

import pytest

import bot


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "fixes.db")
    bot.init_database()
    monkeypatch.setattr(bot, "ADMIN_IDS", {1})
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    return type("Shop", (), {})


# --- #10 timezone-aware expiry -------------------------------------------------

def test_traffic_with_z_suffix_expiry_is_not_reported_as_unlimited():
    client = bot.PasarGuardClient({"base_url": "https://pg.example", "api_token": "k" * 12, "panel_type": "pasarguard"},
                                  transport=__import__("httpx").MockTransport(
                                      lambda request: __import__("httpx").Response(200, json={
                                          "username": "u", "status": "active", "used_traffic": 0, "data_limit": 100,
                                          "expire": "2030-01-01T00:00:00Z"})))
    traffic = asyncio.run(client.get_traffic("u"))
    assert traffic["expiryTime"] > 0, "a Z-suffixed expiry must not be read as 'never'"
    assert "بدون انقضا" not in bot.format_traffic_status(traffic)


def test_traffic_with_offset_expiry():
    client = bot.PasarGuardClient({"base_url": "https://pg.example", "api_token": "k" * 12, "panel_type": "pasarguard"},
                                  transport=__import__("httpx").MockTransport(
                                      lambda request: __import__("httpx").Response(200, json={
                                          "username": "u", "status": "active", "used_traffic": 0, "data_limit": 100,
                                          "expire": "2030-01-01T00:00:00+03:30"})))
    assert asyncio.run(client.get_traffic("u"))["expiryTime"] > 0


def test_traffic_garbage_expiry_is_zero_but_not_a_crash():
    client = bot.PasarGuardClient({"base_url": "https://pg.example", "api_token": "k" * 12, "panel_type": "pasarguard"},
                                  transport=__import__("httpx").MockTransport(
                                      lambda request: __import__("httpx").Response(200, json={
                                          "username": "u", "status": "active", "used_traffic": 0, "data_limit": 100,
                                          "expire": "not-a-date"})))
    assert asyncio.run(client.get_traffic("u"))["expiryTime"] == 0


# --- #11 / #13 dead admin buttons ---------------------------------------------

def test_every_admin_keyboard_button_has_a_handler(shop):
    """A button that nothing answers is a dead end for the admin."""
    import re

    source = open(bot.__file__, encoding="utf-8").read()
    def normalize(token: str) -> str:
        # literal strings in the source may carry \uXXXX escapes; compare the
        # decoded form (tokens are Python string bodies without quotes).
        return token.replace("\\u200c", "\u200c")

    texts = {normalize(m) for m in re.findall(r'KeyboardButton\(text="([^"]+)"\)', source)}
    handlers = {normalize(m) for m in re.findall(r'@dp\.message\(F\.text == "([^"]+)"\)', source)}
    unhandled = sorted(t for t in texts if t not in handlers and t != "❌ لغو")
    assert unhandled == [], unhandled


def test_button_layout_button_opens_the_web_layout_page_hint(shop):
    """#13: the button must at least answer with something useful."""
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 1})()
    message.text = "🧩 چیدمان دکمه‌ها"
    message.sent = []

    async def answer(text, **kwargs):
        message.sent.append(text)

    message.answer = answer
    async def run():
        await bot.button_layout_handler(message, FakeState())

    asyncio.run(run())
    assert message.sent and "وب‌پنل" in message.sent[0]


# --- #12 cancel in the product-edit states ------------------------------------

def _edit_state_message(text):
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 1})()
    message.text = text
    message.sent = []

    async def answer(text, **kwargs):
        message.sent.append(text)

    message.answer = answer
    return message


class FakeState:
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


def test_cancel_text_is_not_saved_as_a_product_name(shop):
    state = FakeState()
    state.data = {"product_id": 1}
    message = _edit_state_message("❌ لغو")
    asyncio.run(bot.receive_product_edit_name(message, state))
    assert message.sent and "لغو" in message.sent[0]
    assert "name" not in state.data


# --- #20 unbounded user list ---------------------------------------------------

def test_users_list_keyboard_uses_a_limit(shop):
    import re
    source = open(bot.__file__, encoding="utf-8").read()
    match = re.search(r"def users_list_keyboard.*?(?=\ndef |\nasync def )", source, re.S)
    assert match, "users_list_keyboard not found"
    body = match.group(0)
    assert "get_users(limit=" in body and "count_users()" in body, "the user list loads every row for every page"
