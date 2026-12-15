"""Tests for dynamic VPN name detection from web panels & subscription pages.

Ensures the usage card NEVER falls back to the default neutral word ('ربات'),
hardcoded brand ('Lite'), or the first network/panel name, and instead detects
the VPN name from the order's web panel (PasarGuard / 3x-ui / subscription page
/ bot admin panel settings).
"""
from __future__ import annotations

import asyncio
import base64
import importlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest


@pytest.fixture()
def bot_env(tmp_path, monkeypatch):
    db_path = tmp_path / "vpn_name_bot.db"
    monkeypatch.setenv("BOT_TOKEN", "123456:TESTTOKENVPNNAME")
    monkeypatch.setenv("ADMIN_IDS", "999001")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "testpass")
    monkeypatch.setenv("WEB_ONLY", "1")
    import bot as bot_mod

    monkeypatch.setattr(bot_mod, "DATABASE_FILE", str(db_path))
    bot_mod.init_database()
    bot_mod.WEB_SESSIONS.clear()
    bot_mod.usage_card_mod.clear_usage_card_cache()
    bot_mod.clear_vpn_name_cache()
    return bot_mod


def _seed_panel_and_order(
    bot_mod,
    *,
    panel_name: str,
    panel_type: str = "pasarguard",
    base_url: str = "https://panel.example.com:2087",
    sub_url: str = "https://panel.example.com:2087/sub/tok123",
    telegram_id: int = 7001,
    product_name: str = "بسته ۵۰ گیگ",
) -> int:
    conn = bot_mod.get_db()
    try:
        now = bot_mod.now_text()
        cur = conn.execute(
            "INSERT INTO xui_panels (name, base_url, api_token, panel_type, subscription_url, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?)",
            (panel_name, base_url, "tok-" + "x" * 12, panel_type, sub_url, now),
        )
        panel_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO categories (name, panel_id, active, created_at) VALUES (?, ?, 1, ?)",
            (f"Cat-{panel_name}", panel_id, now),
        )
        cat_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO products (category_id, name, volume_gb, duration_days, price, sort_order, active, created_at) "
            "VALUES (?, ?, 50, 30, 120000, 0, 1, ?)",
            (cat_id, product_name, now),
        )
        prod_id = cur.lastrowid
        cur = conn.execute(
            """
            INSERT INTO orders (
                telegram_id, product_id, amount, status, xui_email,
                subscription_url, delivered_config, created_at, expires_at, approved_at
            ) VALUES (?, ?, 120000, 'approved', 'user_vpn', ?, ?, ?, ?, ?)
            """,
            (telegram_id, prod_id, sub_url, sub_url, now, now, now),
        )
        order_id = cur.lastrowid
        conn.commit()
        return int(order_id)
    finally:
        conn.close()


def _make_callback(bot_mod, data: str, user_id: int = 7001, has_photo: bool = False):
    msg = SimpleNamespace(
        photo=[SimpleNamespace(file_id="f1")] if has_photo else [],
        answer=AsyncMock(),
        answer_photo=AsyncMock(),
        edit_media=AsyncMock(),
        delete=AsyncMock(),
    )
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=msg,
        answer=AsyncMock(),
    )


def test_extract_vpn_name_from_headers_base64_and_plain(bot_env):
    encoded = "base64:" + base64.b64encode("Aqua VPN".encode("utf-8")).decode("ascii")
    assert bot_env.extract_vpn_name_from_headers({"Profile-Title": encoded}) == "Aqua VPN"

    encoded_fa = "base64:" + base64.b64encode("آوا نت VIP".encode("utf-8")).decode("ascii")
    assert bot_env.extract_vpn_name_from_headers({"profile-title": encoded_fa}) == "آوا نت VIP"

    assert bot_env.extract_vpn_name_from_headers({"Profile-Title": "  Hyper VPN  "}) == "Hyper VPN"
    assert bot_env.extract_vpn_name_from_headers({"Content-Type": "text/html"}) is None


def test_extract_vpn_name_from_html_titles_and_meta(bot_env):
    # Matches user's reference ring/sub template format
    assert bot_env.extract_vpn_name_from_html("<html><head><title>Aqua VPN: حجم اشتراک</title></head></html>") == "Aqua VPN"
    assert bot_env.extract_vpn_name_from_html("<title>Aqua VPN | Subscription</title>") == "Aqua VPN"
    assert bot_env.extract_vpn_name_from_html("<title>آوا نت &amp; VPN</title>") == "آوا نت & VPN"
    assert bot_env.extract_vpn_name_from_html('<meta name="application-name" content="Aqua VPN">') == "Aqua VPN"
    assert bot_env.extract_vpn_name_from_html('<meta property="og:site_name" content="Cobra VPN">') == "Cobra VPN"

    # Generic/error titles must NOT be treated as VPN names
    for generic in ("404 Not Found", "Error", "PasarGuard", "3x-ui", "Subscription", "Login"):
        assert bot_env.extract_vpn_name_from_html(f"<title>{generic}</title>") is None


def test_pasarguard_and_xui_clients_get_vpn_name(bot_env):
    def pg_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/admin"
        return httpx.Response(200, json={"username": "admin", "profile_title": "Aqua VPN"})

    pg = bot_env.PasarGuardClient(
        {"base_url": "https://pg.example:2087", "api_token": "k" * 12, "panel_type": "pasarguard"},
        transport=httpx.MockTransport(pg_handler),
    )
    assert asyncio.run(pg.get_vpn_name()) == "Aqua VPN"

    # Null profile_title returns None cleanly
    pg_empty = bot_env.PasarGuardClient(
        {"base_url": "https://pg.example:2087", "api_token": "k" * 12, "panel_type": "pasarguard"},
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"username": "admin", "profile_title": None})),
    )
    assert asyncio.run(pg_empty.get_vpn_name()) is None

    # 3x-ui /panel/api/setting/all -> subTitle
    def xui_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/panel/api/setting/all":
            return httpx.Response(200, json={"success": True, "obj": {"subTitle": "Turbo VPN"}})
        return httpx.Response(404, json={"success": False})

    xui = bot_env.XUIClient(
        {"base_url": "https://xui.example:2053", "api_token": "k" * 12, "panel_type": "xui"},
        transport=httpx.MockTransport(xui_handler),
    )
    assert asyncio.run(xui.get_vpn_name()) == "Turbo VPN"

    # 3x-ui fallback to /panel/setting/all when /panel/api/setting/all is 404
    def xui_legacy_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/panel/setting/all":
            return httpx.Response(200, json={"success": True, "obj": {"subTitle": "Legacy VPN"}})
        return httpx.Response(404, json={"success": False})

    xui_legacy = bot_env.XUIClient(
        {"base_url": "https://xui2.example:2053", "api_token": "k" * 12, "panel_type": "xui"},
        transport=httpx.MockTransport(xui_legacy_handler),
    )
    assert asyncio.run(xui_legacy.get_vpn_name()) == "Legacy VPN"


def test_detect_vpn_name_from_subscription_page(bot_env):
    def sub_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/with-header"):
            b64 = base64.b64encode("آکوا وی‌پی‌ان".encode("utf-8")).decode("ascii")
            return httpx.Response(200, headers={"Profile-Title": f"base64:{b64}"}, text="<title>Ignored</title>")
        if request.url.path.endswith("/with-html"):
            return httpx.Response(200, text="<html><head><title>Aqua VPN: حجم اشتراک</title></head></html>")
        return httpx.Response(404, text="<title>404 Not Found</title>")

    transport = httpx.MockTransport(sub_handler)
    assert (
        asyncio.run(
            bot_env.detect_vpn_name_from_subscription("https://sub.example.com/with-header", transport=transport)
        )
        == "آکوا وی‌پی‌ان"
    )
    assert (
        asyncio.run(
            bot_env.detect_vpn_name_from_subscription("https://sub.example.com/with-html", transport=transport)
        )
        == "Aqua VPN"
    )
    assert (
        asyncio.run(
            bot_env.detect_vpn_name_from_subscription("https://sub.example.com/missing", transport=transport)
        )
        is None
    )
    # Non-http schemes are refused
    assert asyncio.run(bot_env.detect_vpn_name_from_subscription("file:///etc/passwd", transport=transport)) is None


def test_resolve_vpn_name_never_uses_default_or_first_panel(bot_env):
    # Seed TWO panels: first panel is "First Network", second panel is "Second VPN"
    order1 = _seed_panel_and_order(
        bot_env,
        panel_name="First Network",
        panel_type="pasarguard",
        base_url="https://p1.example:2087",
        sub_url="https://p1.example:2087/sub/u1",
        telegram_id=8001,
    )
    order2 = _seed_panel_and_order(
        bot_env,
        panel_name="Second VPN",
        panel_type="pasarguard",
        base_url="https://p2.example:2087",
        sub_url="https://p2.example:2087/sub/u2",
        telegram_id=8002,
    )

    row2 = bot_env._load_order_usage_row(order2, 8002)
    assert row2 is not None
    assert row2["panel_name"] == "Second VPN"

    class _NoTitlePanel:
        async def get_vpn_name(self):
            return None

    # No bot brand_name set, no panel profile_title -> MUST pick order2's own panel ("Second VPN"),
    # NEVER "First Network" and NEVER "ربات".
    name, source = asyncio.run(
        bot_env.resolve_card_vpn_name(row2, client=_NoTitlePanel(), sub_url="", probe_sub=False)
    )
    assert name == "Second VPN"
    assert name != "ربات"
    assert name != "First Network"

    # Live panel API profile_title overrides generic DB panel label
    bot_env.clear_vpn_name_cache()
    class _TitledPanel:
        async def get_vpn_name(self):
            return "Aqua VPN"

    name_pg, source_pg = asyncio.run(
        bot_env.resolve_card_vpn_name(row2, client=_TitledPanel(), sub_url="", probe_sub=False)
    )
    assert name_pg == "Aqua VPN"
    assert source_pg == "panel_api"

    # Explicit card brand setting in bot web panel takes top precedence
    bot_env.set_bot_setting("usage_card_brand_name", "Custom Card Brand")
    name_ov, source_ov = asyncio.run(
        bot_env.resolve_card_vpn_name(row2, client=_TitledPanel(), sub_url="", probe_sub=False)
    )
    assert name_ov == "Custom Card Brand"
    assert source_ov == "usage_card_setting"


def test_resolve_vpn_name_empty_when_nothing_configured_never_returns_default_word(bot_env):
    # Even when brand_name() returns "ربات", an unconfigured card with no panel gets "" (never "ربات")
    assert bot_env.brand_name() == "ربات"
    name, source = asyncio.run(bot_env.resolve_card_vpn_name(None, client=None, sub_url="", probe_sub=False))
    assert name == ""
    assert "ربات" not in name
    assert "Lite" not in name


def test_cache_key_changes_when_vpn_name_changes(bot_env):
    import usage_card as uc

    data = uc.UsageCardData(
        config_id=99,
        username="u1",
        used_bytes=5 * 1024**3,
        total_bytes=50 * 1024**3,
        expiry_ms=int(time.time() * 1000) + 10 * 86_400_000,
        status="active",
        service_name="بسته ۵۰ گیگ",
    )
    k1 = uc.card_cache_key(data, uc.CardSettings(brand_name="Aqua VPN"))
    k2 = uc.card_cache_key(data, uc.CardSettings(brand_name="Cobra VPN"))
    assert k1 != k2


def test_telegram_usage_card_displays_detected_vpn_name_not_first_panel(bot_env, monkeypatch):
    import usage_card as uc

    _seed_panel_and_order(
        bot_env,
        panel_name="First Network",
        panel_type="pasarguard",
        base_url="https://first.example:2087",
        sub_url="https://first.example:2087/sub/aaa",
        telegram_id=9001,
    )
    order2 = _seed_panel_and_order(
        bot_env,
        panel_name="PasarGuard اصلی",
        panel_type="pasarguard",
        base_url="https://second.example:2087",
        sub_url="https://second.example:2087/sub/bbb",
        telegram_id=9002,
    )

    sample_traffic = {
        "up": 1 * 1024**3,
        "down": 4 * 1024**3,
        "total": 50 * 1024**3,
        "expiryTime": int(time.time() * 1000) + 20 * 86_400_000,
        "enable": True,
    }

    class _FakePG:
        async def get_traffic(self, email):
            return sample_traffic

        async def get_vpn_name(self):
            return "Aqua VPN"

    monkeypatch.setattr(bot_env, "panel_client", lambda row: _FakePG())

    captured: list[uc.CardSettings] = []
    real_render = uc.render_usage_card_async

    async def _spy_render(data, *args, settings=None, **kwargs):
        captured.append(settings)
        return await real_render(data, *args, settings=settings, **kwargs)

    monkeypatch.setattr(bot_env.usage_card_mod, "render_usage_card_async", _spy_render)

    cb = _make_callback(bot_env, f"subscription_traffic:{order2}", user_id=9002)
    asyncio.run(bot_env.subscription_traffic_callback(cb))
    cb.message.answer_photo.assert_awaited_once()
    assert len(captured) == 1
    assert captured[0].brand_name == "Aqua VPN"
    assert captured[0].brand_name != "ربات"
    assert captured[0].brand_name != "First Network"

    # Refresh callback also passes the detected VPN name
    cb_ref = _make_callback(bot_env, f"sub_refresh:{order2}", user_id=9002, has_photo=True)
    asyncio.run(bot_env.subscription_refresh_callback(cb_ref))
    cb_ref.message.edit_media.assert_awaited_once()
    assert len(captured) == 2
    assert captured[1].brand_name == "Aqua VPN"


def test_web_panel_usage_card_preview_and_edit_cache_invalidation(bot_env, monkeypatch):
    from fastapi.testclient import TestClient

    _seed_panel_and_order(
        bot_env,
        panel_name="Aqua VPN",
        panel_type="pasarguard",
        base_url="https://aqua.example:2087",
        sub_url="https://aqua.example:2087/sub/prev",
        telegram_id=9100,
    )

    class _FakePG:
        def __init__(self, panel, transport=None):
            self.panel = panel

        async def get_vpn_name(self):
            return "Aqua Live VPN"

    monkeypatch.setattr(bot_env, "panel_client", lambda panel, transport=None: _FakePG(panel, transport=transport))

    client = TestClient(bot_env.app)
    r = client.post("/admin/login", data={"password": "testpass"}, follow_redirects=False)
    assert r.status_code == 303
    sess = client.cookies.get(bot_env.WEB_SESSION_COOKIE)
    csrf = bot_env.WEB_SESSIONS[sess]["csrf"]

    # Usage card settings page does NOT fall back to placeholder "ربات"
    page = client.get("/admin?section=usage_card")
    assert page.status_code == 200
    assert "value='ربات'" not in page.text
    assert "placeholder='ربات'" not in page.text

    # Live preview renders cleanly using detected VPN name
    captured = []
    real_render = bot_env.usage_card_mod.render_usage_card_async

    async def _spy(data, *args, settings=None, **kwargs):
        captured.append(settings)
        return await real_render(data, *args, settings=settings, **kwargs)

    monkeypatch.setattr(bot_env.usage_card_mod, "render_usage_card_async", _spy)
    prev = client.get("/admin/usage-card/preview.png")
    assert prev.status_code == 200
    assert captured and captured[0].brand_name == "Aqua Live VPN"

    # Editing a panel clears card cache & VPN cache
    bot_env.usage_card_mod._CARD_CACHE[("dummy", 1)] = (time.monotonic() + 60, b"x", "png")
    panels = bot_env.get_all_xui_panels()
    pid = panels[0]["id"]
    edit_resp = client.post(
        f"/admin/panel/{pid}/edit",
        data={
            "name": "Aqua Renamed",
            "base_url": "https://aqua.example:2087",
            "subscription_url": "https://aqua.example:2087/sub/prev",
            "active": "1",
            "csrf_token": csrf,
        },
        headers={"X-CSRF-Token": csrf},
        follow_redirects=False,
    )
    assert edit_resp.status_code == 303
    assert len(bot_env.usage_card_mod._CARD_CACHE) == 0
    assert len(bot_env._VPN_NAME_CACHE) == 0


def test_detect_panel_vpn_name_multi_panel_never_picks_first_panel(bot_env, monkeypatch):
    _seed_panel_and_order(
        bot_env,
        panel_name="First Panel",
        panel_type="pasarguard",
        base_url="https://p1.example:2087",
        sub_url="https://p1.example:2087/sub/a",
        telegram_id=9201,
    )
    _seed_panel_and_order(
        bot_env,
        panel_name="Second Panel",
        panel_type="pasarguard",
        base_url="https://p2.example:2087",
        sub_url="https://p2.example:2087/sub/b",
        telegram_id=9202,
    )

    # When neither panel exposes a VPN title, detect_panel_vpn_name must NOT pick "First Panel"
    class _NoTitle:
        async def get_vpn_name(self):
            return None

    monkeypatch.setattr(bot_env, "panel_client", lambda panel, transport=None: _NoTitle())
    bot_env.clear_vpn_name_cache()
    name_none, src_none = asyncio.run(bot_env.detect_panel_vpn_name(probe_sub=False))
    assert name_none == ""
    assert src_none == ""

    # When the second panel exposes a real API VPN title, detect_panel_vpn_name finds it
    class _MixedClient:
        def __init__(self, panel, transport=None):
            self.base = panel["base_url"]

        async def get_vpn_name(self):
            return "Real Second VPN" if "p2." in self.base else None

    bot_env.clear_vpn_name_cache()
    monkeypatch.setattr(bot_env, "panel_client", lambda panel, transport=None: _MixedClient(panel, transport=transport))
    name_found, src_found = asyncio.run(bot_env.detect_panel_vpn_name(probe_sub=False))
    assert name_found == "Real Second VPN"
    assert src_found == "panel_api"


def test_render_usage_card_with_detected_vpn_name_and_no_logo(bot_env):
    import usage_card as uc

    data = uc.UsageCardData(
        config_id=500,
        username="vpn_user",
        used_bytes=10 * 1024**3,
        total_bytes=50 * 1024**3,
        expiry_ms=int(time.time() * 1000) + 15 * 86_400_000,
        status="active",
        service_name="بسته ۵۰ گیگ",
    )
    settings = uc.CardSettings(brand_name="Aqua VPN", show_logo=False, notice_text="")
    buf = uc.render_usage_card(data, settings=settings)
    raw = buf.getvalue()
    assert len(raw) > 10_000
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"

