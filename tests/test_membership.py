"""Tests for Feature 1: Multi-channel mandatory membership (cache, fail-open, admin verify, web UI, post-join continuation)."""

from __future__ import annotations

import asyncio
import importlib
import os
import sqlite3
import sys
import types
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

import membership


def _load_bot(tmp_path, monkeypatch, extra_env=None):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("WEB_ONLY", "1")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    monkeypatch.setenv("REQUIRED_CHANNEL", "")
    if extra_env:
        for k, v in extra_env.items():
            monkeypatch.setenv(k, v)
    sys.modules.pop("bot", None)
    mod = importlib.import_module("bot")
    mod.init_database()
    mod.membership_cache.clear()
    mod.alert_rate_limiter.clear()
    return mod


def test_public_and_private_channel_validation():
    pub = membership.normalize_channel_input("my_channel")
    assert pub.chat_id == "@my_channel"
    assert pub.invite_link == "https://t.me/my_channel"
    assert pub.is_private is False
    assert membership.validate_channel_input(pub) is None

    pub_url = membership.normalize_channel_input("https://t.me/NewsChannel1")
    assert pub_url.chat_id == "@NewsChannel1"
    assert membership.validate_channel_input(pub_url) is None

    priv = membership.normalize_channel_input("-1001234567890", raw_is_private=True)
    assert membership.validate_channel_input(priv) == "join_err_private_needs_link"

    priv_ok = membership.normalize_channel_input(
        "-1001234567890",
        raw_invite_link="https://t.me/+AbCdEfGh1234",
        raw_is_private=True,
    )
    assert membership.validate_channel_input(priv_ok) is None

    bad = membership.normalize_channel_input("not_valid!")
    assert membership.validate_channel_input(bad) == "join_err_invalid_channel"


def test_verify_bot_is_channel_admin_checks_status(tmp_path, monkeypatch):
    _load_bot(tmp_path, monkeypatch)

    class FakeBotOK:
        async def get_me(self):
            return types.SimpleNamespace(id=999999)

        async def get_chat(self, chat_id):
            return types.SimpleNamespace(id=-1001234567890, title="کانال خصوصی", username=None)

        async def get_chat_member(self, chat_id, user_id):
            assert str(chat_id) == "-1001234567890"
            assert user_id == 999999
            return types.SimpleNamespace(status="administrator")

        async def export_chat_invite_link(self, chat_id):
            return "https://t.me/+ExportedLink99"

    ch_in = membership.normalize_channel_input("-1001234567890", raw_is_private=True)
    res = asyncio.run(membership.verify_bot_is_channel_admin(FakeBotOK(), ch_in))
    assert res.ok is True
    assert res.chat_id == "-1001234567890"
    assert res.title == "کانال خصوصی"
    assert res.invite_link == "https://t.me/+ExportedLink99"
    assert res.is_private is True

    class FakeBotNotAdmin:
        async def get_me(self):
            return types.SimpleNamespace(id=999999)

        async def get_chat(self, chat_id):
            return types.SimpleNamespace(id=-1001234567890, title="Test", username=None)

        async def get_chat_member(self, chat_id, user_id):
            return types.SimpleNamespace(status="member")

    res2 = asyncio.run(membership.verify_bot_is_channel_admin(FakeBotNotAdmin(), ch_in))
    assert res2.ok is False
    assert res2.error_key == "join_err_bot_not_admin"


def test_membership_cache_ttl_and_force_bypass():
    now = [1000.0]
    cache = membership.MembershipCache(clock=lambda: now[0])
    calls = []

    class FakeBot:
        def __init__(self):
            self.joined = False

        async def get_chat_member(self, chat_id, user_id):
            calls.append((chat_id, user_id))
            return types.SimpleNamespace(status="member" if self.joined else "left")

    bot_obj = FakeBot()
    channels = [
        {"id": 1, "chat_id": "@ch_one", "title": "Channel 1", "invite_link": "https://t.me/ch_one", "is_private": 0},
        {"id": 2, "chat_id": "-1001234567890", "title": "Private 2", "invite_link": "https://t.me/+Invite2", "is_private": 1},
    ]

    # First check -> misses both channels (2 API calls)
    r1 = asyncio.run(membership.check_user_membership(bot_obj, 50, channels, cache=cache, cache_ttl=45))
    assert r1.passed is False
    assert len(r1.missing_channels) == 2
    assert len(calls) == 2

    # Second check within TTL -> hits cache (still 2 calls total)
    r2 = asyncio.run(membership.check_user_membership(bot_obj, 50, channels, cache=cache, cache_ttl=45))
    assert r2.passed is False
    assert len(r2.missing_channels) == 2
    assert len(calls) == 2

    # Force re-check after user joins both -> bypasses cache, passes, caches True
    bot_obj.joined = True
    r3 = asyncio.run(membership.check_user_membership(bot_obj, 50, channels, cache=cache, cache_ttl=45, force=True))
    assert r3.passed is True
    assert r3.missing_channels == []
    assert len(calls) == 4

    # Next check within TTL -> served from cache
    r4 = asyncio.run(membership.check_user_membership(bot_obj, 50, channels, cache=cache, cache_ttl=45))
    assert r4.passed is True
    assert len(calls) == 4

    # Advance past TTL -> re-queries Telegram
    now[0] += 46
    r5 = asyncio.run(membership.check_user_membership(bot_obj, 50, channels, cache=cache, cache_ttl=45))
    assert r5.passed is True
    assert len(calls) == 6


def test_fail_open_skips_broken_channel_and_rate_limits_alerts(tmp_path, monkeypatch):
    store = _load_bot(tmp_path, monkeypatch)
    now = [5000.0]
    limiter = membership.AlertRateLimiter(clock=lambda: now[0])
    monkeypatch.setattr(store, "alert_rate_limiter", limiter)

    membership.add_required_channel(
        store.get_db,
        store.now_text,
        chat_id="@good_ch",
        title="کانال سالم",
        invite_link="https://t.me/good_ch",
        is_private=False,
    )
    membership.add_required_channel(
        store.get_db,
        store.now_text,
        chat_id="@broken_ch",
        title="کانال خراب",
        invite_link="https://t.me/broken_ch",
        is_private=False,
    )

    alerts = []

    async def fake_notify(msg, parse_mode=None, keyboard=None):
        alerts.append(msg)

    monkeypatch.setattr(store, "notify_admins", fake_notify)

    class FakeBot:
        async def get_chat_member(self, chat_id, user_id):
            if chat_id == "@broken_ch":
                raise RuntimeError("Chat not found")
            return types.SimpleNamespace(status="member")

    monkeypatch.setattr(store, "bot", FakeBot())

    # User is member of @good_ch; @broken_ch errors -> fail-open passes & alerts once
    r1 = asyncio.run(store.check_user_required_channels(777))
    assert r1.passed is True
    assert len(r1.failed_open_channels) == 1
    assert len(alerts) == 1
    assert "@broken_ch" in alerts[0]

    # Second check within cooldown -> still passes, does NOT spam admins
    store.membership_cache.clear()
    r2 = asyncio.run(store.check_user_required_channels(777))
    assert r2.passed is True
    assert len(alerts) == 1

    # After cooldown expires -> alerts once more
    now[0] += 2000
    store.membership_cache.clear()
    r3 = asyncio.run(store.check_user_required_channels(777))
    assert r3.passed is True
    assert len(alerts) == 2


def test_admin_exempt_and_global_switch_off(tmp_path, monkeypatch):
    store = _load_bot(tmp_path, monkeypatch)
    membership.add_required_channel(
        store.get_db,
        store.now_text,
        chat_id="@vip_ch",
        title="VIP",
        invite_link="https://t.me/vip_ch",
        is_private=False,
    )

    called = []

    class FakeBot:
        async def get_chat_member(self, chat_id, user_id):
            called.append((chat_id, user_id))
            return types.SimpleNamespace(status="left")

    monkeypatch.setattr(store, "bot", FakeBot())

    # Admin is exempt
    res_admin = asyncio.run(store.check_user_required_channels(1))
    assert res_admin.passed is True
    assert called == []

    # Non-admin blocked when global switch is ON
    res_user_on = asyncio.run(store.check_user_required_channels(42))
    assert res_user_on.passed is False
    assert len(res_user_on.missing_channels) == 1

    # Turn global switch OFF -> non-admin allowed without hitting Telegram
    store.set_bot_setting(membership.SETTING_ENABLED, "0")
    store.membership_cache.clear()
    called.clear()
    res_user_off = asyncio.run(store.check_user_required_channels(42))
    assert res_user_off.passed is True
    assert called == []


def test_post_join_callback_continues_original_action(tmp_path, monkeypatch):
    store = _load_bot(tmp_path, monkeypatch)
    panel_id = store.create_xui_panel("P", "https://p.example", "tok123", "https://sub.example/{sub_id}")
    cat_id = store.create_category("VIP", panel_id, [1])
    prod_id = store.create_product("پکیج تستی", 30, 20, 80000, cat_id)

    membership.add_required_channel(
        store.get_db,
        store.now_text,
        chat_id="@ch1",
        title="کانال اول",
        invite_link="https://t.me/ch1",
        is_private=False,
    )
    membership.add_required_channel(
        store.get_db,
        store.now_text,
        chat_id="@ch2",
        title="کانال دوم",
        invite_link="https://t.me/ch2",
        is_private=False,
    )

    joined_set = {"@ch1"}

    class FakeBot:
        async def get_chat_member(self, chat_id, user_id):
            return types.SimpleNamespace(status="member" if chat_id in joined_set else "left")

    monkeypatch.setattr(store, "bot", FakeBot())

    sent = []

    class FakeMessage:
        async def answer(self, text, **kwargs):
            sent.append(("answer", text, kwargs))

        async def delete(self):
            sent.append(("delete", None, {}))

        async def edit_reply_markup(self, **kwargs):
            sent.append(("edit_reply_markup", None, kwargs))

    class FakeState:
        def __init__(self):
            self.data = {}
            self.state = None

        async def clear(self):
            self.state = None
            self.data = {}

        async def update_data(self, **kw):
            self.data.update(kw)

    class FakeCallback:
        def __init__(self, data):
            self.data = data
            self.from_user = types.SimpleNamespace(id=88, username="u88", first_name="User88")
            self.message = FakeMessage()
            self.answers = []

        async def answer(self, text="", show_alert=False):
            self.answers.append((text, show_alert))

    # 1) User clicks check_join:bp:<prod_id> while only in @ch1 -> missing @ch2
    cb_partial = FakeCallback(f"check_join:bp:{prod_id}")
    asyncio.run(store.check_join_callback(cb_partial, FakeState()))
    assert cb_partial.answers and cb_partial.answers[-1][1] is True
    edit_calls = [item for item in sent if item[0] == "edit_reply_markup"]
    assert edit_calls
    kb_rows = edit_calls[-1][2]["reply_markup"].inline_keyboard
    urls = [btn.url for row in kb_rows for btn in row if btn.url]
    assert urls == ["https://t.me/ch2"]

    # 2) User joins @ch2 and clicks check_join:bp:<prod_id> -> continues directly to buy_product_for!
    joined_set.add("@ch2")
    sent.clear()
    cb_full = FakeCallback(f"check_join:bp:{prod_id}")
    asyncio.run(store.check_join_callback(cb_full, FakeState()))
    assert any(item[0] == "answer" and "روش پرداخت" in item[1] for item in sent), sent


def test_web_panel_channels_crud_and_admin_verification(tmp_path, monkeypatch):
    store = _load_bot(tmp_path, monkeypatch)

    class FakeBot:
        def __init__(self):
            self.allow_admin = True

        async def get_me(self):
            return types.SimpleNamespace(id=555)

        async def get_chat(self, chat_id):
            return types.SimpleNamespace(id=chat_id, title="کانال نمونه", username="sample_ch")

        async def get_chat_member(self, chat_id, user_id):
            return types.SimpleNamespace(status="administrator" if self.allow_admin else "left")

    fake_bot = FakeBot()
    monkeypatch.setattr(store, "bot", fake_bot)

    client = TestClient(store.app)
    store.WEB_SESSIONS["sess-ch"] = {"expires": store.time.time() + 3600}
    client.cookies.set(store.WEB_SESSION_COOKIE, "sess-ch")
    csrf = store._get_csrf_token(type("Req", (), {"cookies": {store.WEB_SESSION_COOKIE: "sess-ch"}})())
    csrf_headers = {"X-CSRF-Token": csrf}

    # GET channels section renders
    r_get = client.get("/admin?section=channels")
    assert r_get.status_code == 200
    assert "عضویت اجباری در کانال‌ها" in r_get.text

    # Adding when bot is NOT admin fails with clear Persian error & does not insert
    fake_bot.allow_admin = False
    r_bad = client.post(
        "/admin/channels/add",
        data={"channel_type": "public", "chat_id": "@sample_ch", "title": "تست"},
        headers=csrf_headers,
        follow_redirects=False,
    )
    assert r_bad.status_code == 303
    assert "ادمین نیست" in unquote(r_bad.headers["location"])
    assert membership.list_required_channels(store.get_db) == []

    # Adding when bot IS admin succeeds
    fake_bot.allow_admin = True
    r_ok = client.post(
        "/admin/channels/add",
        data={"channel_type": "public", "chat_id": "@sample_ch", "title": "کانال نمونه", "sort_order": "10"},
        headers=csrf_headers,
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    rows = membership.list_required_channels(store.get_db)
    assert len(rows) == 1
    assert rows[0]["chat_id"] == "@sample_ch"
    assert rows[0]["sort_order"] == 10

    ch_id = rows[0]["id"]

    # Toggle off & global switch off
    r_tog = client.post(f"/admin/channels/{ch_id}/toggle", headers=csrf_headers, follow_redirects=False)
    assert r_tog.status_code == 303
    assert membership.list_required_channels(store.get_db, active_only=True) == []

    r_glob = client.post(
        "/admin/channels/global",
        data={"cache_ttl": "35"},  # enabled omitted => off
        headers=csrf_headers,
        follow_redirects=False,
    )
    assert r_glob.status_code == 303
    assert membership.is_membership_globally_enabled(store.get_bot_setting) is False
    assert membership.get_membership_cache_ttl(store.get_bot_setting) == 35

    # Delete channel
    r_del = client.post(f"/admin/channels/{ch_id}/delete", headers=csrf_headers, follow_redirects=False)
    assert r_del.status_code == 303
    assert membership.list_required_channels(store.get_db) == []


def test_legacy_env_required_channel_migrates_once(tmp_path, monkeypatch):
    store = _load_bot(tmp_path, monkeypatch, extra_env={"REQUIRED_CHANNEL": "@old_env_channel"})
    store.init_database()
    rows = membership.list_required_channels(store.get_db)
    assert any(r["chat_id"] == "@old_env_channel" for r in rows)

    # Deleting it and re-running init_database must NOT resurrect it
    for r in rows:
        membership.delete_required_channel(store.get_db, r["id"])
    store.init_database()
    assert membership.list_required_channels(store.get_db) == []
