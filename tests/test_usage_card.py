"""Tests for Feature 3: Usage Card Image rendering, Telegram handlers & Web Panel."""

from __future__ import annotations

import asyncio
import importlib
import io
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

import usage_card as uc

ARTIFACTS_DIR = Path(__file__).resolve().parent / "artifacts"
GB = 1024 ** 3
MB = 1024 ** 2
TB = 1024 ** 4
FIXED_NOW_MS = int(datetime(2026, 12, 15, 12, 0, tzinfo=ZoneInfo("Asia/Tehran")).timestamp() * 1000)


def _open_valid_image(raw_bytes: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(raw_bytes))
    img.verify()
    img = Image.open(io.BytesIO(raw_bytes))
    assert img.width >= 800 and img.height >= 1200
    return img


# ── Pure Renderer Tests (All Spec Edge Cases) ────────────────────────────────


def test_render_standard_active_cyan():
    data = uc.UsageCardData(
        config_id=101,
        username="mahdi_vip",
        used_bytes=12.5 * GB,
        total_bytes=50.0 * GB,
        expiry_ms=FIXED_NOW_MS + 28 * 86_400_000,
        status="active",
        service_name="بسته ۵۰ گیگ VIP",
        now_ms=FIXED_NOW_MS,
    )
    buf = uc.render_usage_card(data)
    img = _open_valid_image(buf.getvalue())
    # 37.5 / 50 = 75% remaining -> cyan mode
    pal = uc.choose_palette(0.75, "active", uc.CardTheme())
    assert pal["mode"] == "cyan"
    assert img.size == (uc.FINAL_W, uc.FINAL_H)


def test_render_amber_warning_range():
    # New blue-glass card: <= 20% remaining -> amber/orange ("warn"), > 20% -> "cyan"
    pal_warn = uc.choose_palette(0.15, "active", uc.CardTheme())
    assert pal_warn["mode"] == "warn"
    assert uc.choose_palette(0.25, "active", uc.CardTheme())["mode"] == "cyan"
    data = uc.UsageCardData(
        config_id=102,
        username="ali_warn",
        used_bytes=42.5 * GB,
        total_bytes=50.0 * GB,
        expiry_ms=FIXED_NOW_MS + 5 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    buf = uc.render_usage_card(data)
    _open_valid_image(buf.getvalue())


def test_render_critical_red_under_15_percent():
    # <= 0 remaining or limited -> danger (red); 10% remaining -> warn (amber)
    assert uc.choose_palette(0.0, "active", uc.CardTheme())["mode"] == "danger"
    assert uc.choose_palette(0.10, "active", uc.CardTheme())["mode"] == "warn"
    data = uc.UsageCardData(
        config_id=103,
        username="low_user",
        used_bytes=45.0 * GB,
        total_bytes=50.0 * GB,
        expiry_ms=FIXED_NOW_MS + 2 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    buf = uc.render_usage_card(data)
    _open_valid_image(buf.getvalue())


def test_render_unlimited_volume_and_time():
    data = uc.UsageCardData(
        config_id=104,
        username="unlimited_user",
        used_bytes=250.0 * GB,
        total_bytes=0,
        expiry_ms=0,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    buf = uc.render_usage_card(data)
    _open_valid_image(buf.getvalue())
    days_lbl, date_lbl, expired = uc.format_expiry_info(0, now_ms=FIXED_NOW_MS)
    assert days_lbl == "نامحدود"
    assert date_lbl == ""
    assert expired is False


def test_render_unlimited_time_only():
    data = uc.UsageCardData(
        config_id=105,
        username="no_expiry_plan",
        used_bytes=10.0 * GB,
        total_bytes=100.0 * GB,
        expiry_ms=0,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    buf = uc.render_usage_card(data)
    _open_valid_image(buf.getvalue())


def test_render_unlimited_volume_only():
    data = uc.UsageCardData(
        config_id=106,
        username="inf_volume_plan",
        used_bytes=50.0 * GB,
        total_bytes=0,
        expiry_ms=FIXED_NOW_MS + 15 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    buf = uc.render_usage_card(data)
    _open_valid_image(buf.getvalue())


def test_render_expired_subscription():
    data = uc.UsageCardData(
        config_id=107,
        username="expired_user",
        used_bytes=30.0 * GB,
        total_bytes=50.0 * GB,
        expiry_ms=FIXED_NOW_MS - 3 * 86_400_000,
        status="active",  # Even if panel says active, expiry_ms in past triggers expired state
        now_ms=FIXED_NOW_MS,
    )
    buf = uc.render_usage_card(data)
    _open_valid_image(buf.getvalue())
    days_lbl, date_lbl, expired = uc.format_expiry_info(
        data.expiry_ms, now_ms=FIXED_NOW_MS, calendar="jalali", digits="fa"
    )
    assert expired is True
    assert days_lbl == "منقضی شده"
    assert "/" in date_lbl


def test_render_zero_bytes_and_100_percent_used():
    # 0 bytes used
    d_zero = uc.UsageCardData(
        config_id=108,
        username="fresh_user",
        used_bytes=0,
        total_bytes=30.0 * GB,
        expiry_ms=FIXED_NOW_MS + 30 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    _open_valid_image(uc.render_usage_card(d_zero).getvalue())

    # 100% used (0 bytes remaining)
    d_full = uc.UsageCardData(
        config_id=109,
        username="exhausted_user",
        used_bytes=30.0 * GB,
        total_bytes=30.0 * GB,
        expiry_ms=FIXED_NOW_MS + 10 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    _open_valid_image(uc.render_usage_card(d_full).getvalue())


def test_render_under_1gb_switches_to_mb():
    num, unit = uc.format_volume_value_unit(450 * MB, digits="fa")
    assert unit == "مگابایت"
    assert "۴۵۰" in num

    d_mb = uc.UsageCardData(
        config_id=110,
        username="small_sub",
        used_bytes=50 * MB,
        total_bytes=500 * MB,
        expiry_ms=FIXED_NOW_MS + 7 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    _open_valid_image(uc.render_usage_card(d_mb).getvalue())

    # Tiny sub-MB positive remaining should still display at least 1 MB, not 0 MB
    num_tiny, unit_tiny = uc.format_volume_value_unit(128 * 1024, digits="en", lang="en")
    assert unit_tiny == "MB"
    assert num_tiny == "1"


def test_render_huge_tb_values():
    num, unit = uc.format_volume_value_unit(5.5 * TB, digits="fa")
    assert unit == "ترابایت"
    assert "۵٫۵" in num

    d_tb = uc.UsageCardData(
        config_id=111,
        username="whale_user",
        used_bytes=12.25 * TB,
        total_bytes=50.0 * TB,
        expiry_ms=FIXED_NOW_MS + 365 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    _open_valid_image(uc.render_usage_card(d_tb).getvalue())


def test_render_very_long_persian_and_emoji_usernames():
    long_name = "کاربر_بسیار_طولانی_آزمایشی_1234567890_🔥🚀💎_SuperLongUsernameForOverflowTest" * 2
    for uname in [
        long_name,
        "🔥🚀💎⚡️🇮🇷",
        "علی‌رضا_محمدی",
        "A",
    ]:
        data = uc.UsageCardData(
            config_id=112,
            username=uname,
            used_bytes=5.0 * GB,
            total_bytes=20.0 * GB,
            expiry_ms=FIXED_NOW_MS + 12 * 86_400_000,
            status="active",
            service_name="سرویس ویژه",
            now_ms=FIXED_NOW_MS,
        )
        _open_valid_image(uc.render_usage_card(data).getvalue())


def test_render_english_digits_and_gregorian_calendar_and_custom_accent():
    data = uc.UsageCardData(
        config_id=113,
        username="en_user",
        used_bytes=15.0 * GB,
        total_bytes=40.0 * GB,
        expiry_ms=FIXED_NOW_MS + 20 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    settings = uc.CardSettings(
        digits="en",
        calendar="gregorian",
        show_lang_chip=True,
        lang_code="EN",
        notice_text="Updated daily",
        brand_name="AvalNet",
        accent_color="#a855f7",
    )
    _open_valid_image(uc.render_usage_card(data, settings=settings).getvalue())
    days_lbl, date_lbl, expired = uc.format_expiry_info(
        data.expiry_ms, now_ms=FIXED_NOW_MS, calendar="gregorian", digits="en"
    )
    assert expired is False
    assert date_lbl == "2027/01/04"


def test_generate_qr_png_valid():
    buf = uc.generate_qr_png("https://example.com/sub/abc123xyz")
    img = Image.open(io.BytesIO(buf.getvalue()))
    img.verify()
    assert buf.tell() == 0


def test_short_ttl_cache_and_async_executor():
    uc.clear_usage_card_cache()
    data = uc.UsageCardData(
        config_id=200,
        username="cached_user",
        used_bytes=5.0 * GB,
        total_bytes=20.0 * GB,
        expiry_ms=FIXED_NOW_MS + 10 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    b1, fmt1, k1 = uc.render_usage_card_cached(data, ttl_seconds=60)
    b2, fmt2, k2 = uc.render_usage_card_cached(data, ttl_seconds=60)
    assert k1 == k2
    assert fmt1 == fmt2
    assert b1 is b2  # cache hit

    b3, _, _ = uc.render_usage_card_cached(data, ttl_seconds=60, force_refresh=True)
    assert b3 is not b1

    # Async executor wrapper works inside asyncio event loop
    b4, fmt4, _ = asyncio.run(uc.render_usage_card_async(data, ttl_seconds=60))
    assert fmt4 in ("png", "jpeg")
    assert len(b4) > 10_000


def test_text_shaping_fit_font_and_non_overlapping_geometry():
    from PIL import ImageDraw

    assert uc._HAS_RAQM is True
    # Logical Persian stays unshaped for Raqm; pure numbers/dates do not force RTL direction
    assert uc.shape_rtl("گیگ باقی‌مانده") == "گیگ باقی‌مانده"
    assert uc._text_kwargs("۳۷٫۵") == {}
    assert uc._text_kwargs("۱۴۰۴/۱۰/۱۲") == {}
    assert uc._text_kwargs("∞") == {}
    assert uc._text_kwargs("گیگ باقی‌مانده") == {"direction": "rtl", "language": "fa"}
    assert uc._text_kwargs("۱۲٫۵ گیگ") == {"direction": "rtl", "language": "fa"}
    assert uc._text_kwargs("سلام mahdi_vip") == {"direction": "rtl", "language": "fa"}

    # _fit_font shrinks long text inside max_width without exceeding bounds
    S = uc.RENDER_SCALE
    long_text = uc.shape_rtl("سلام VeryLongEnglishUsernameWithoutSpaces1234567890")
    fitted, fitted_text = uc._fit_font(long_text, 600, 44, 20, bold=True)
    assert uc._width(fitted_text, fitted) <= 600

    # Verify hero big_val & caption inside the gauge lens never vertically collide
    canvas = Image.new("RGB", (uc.FINAL_W * S, 400), (0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    for val_text, start_sz in [("۳۷٫۵", 150), ("۱۲۳۴٫۵", 150), ("۰", 150), ("نامحدود", 92)]:
        f_v, v_txt = uc._fit_font(val_text, 310, start_sz, 56, bold=True)
        bv = uc._text_bbox(draw, v_txt, f_v)
        v_bot = -26 * S + (bv[3] - bv[1]) / 2.0
        f_u, u_txt = uc._fit_font("ترابایت باقی‌مانده", 300, 40, 28, bold=False)
        bu = uc._text_bbox(draw, u_txt, f_u)
        u_top = 82 * S - (bu[3] - bu[1]) / 2.0
        assert (u_top - v_bot) >= 20 * S


def test_generate_and_verify_sample_artifacts():
    """Save reviewable sample renders into tests/artifacts/ and verify each file."""
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    samples = [
        (
            "sample_normal_cyan.png",
            uc.UsageCardData(
                config_id=1,
                username="mahdi_vip",
                used_bytes=12.5 * GB,
                total_bytes=50.0 * GB,
                expiry_ms=FIXED_NOW_MS + 28 * 86_400_000,
                status="active",
                service_name="اشتراک ۵۰ گیگ VIP",
                now_ms=FIXED_NOW_MS,
            ),
            uc.CardSettings(brand_name="آوال نت", notice_text="روزانه آپدیت می‌شود"),
        ),
        (
            "sample_low_amber.png",
            uc.UsageCardData(
                config_id=2,
                username="ali_pro",
                used_bytes=38.0 * GB,
                total_bytes=50.0 * GB,
                expiry_ms=FIXED_NOW_MS + 6 * 86_400_000,
                status="active",
                service_name="بسته ماهانه پرو",
                now_ms=FIXED_NOW_MS,
            ),
            uc.CardSettings(brand_name="آوال نت", show_lang_chip=True, lang_code="FA", notice_text="روزانه آپدیت می‌شود"),
        ),
        (
            "sample_unlimited.png",
            uc.UsageCardData(
                config_id=3,
                username="sara_unlimited",
                used_bytes=125.4 * GB,
                total_bytes=0,
                expiry_ms=0,
                status="active",
                service_name="اشتراک نامحدود",
                now_ms=FIXED_NOW_MS,
            ),
            uc.CardSettings(brand_name="آوال نت", notice_text=""),
        ),
        (
            "sample_expired.png",
            uc.UsageCardData(
                config_id=4,
                username="reza_test",
                used_bytes=50.0 * GB,
                total_bytes=50.0 * GB,
                expiry_ms=FIXED_NOW_MS - 2 * 86_400_000,
                status="expired",
                service_name="بسته یک‌ماهه",
                now_ms=FIXED_NOW_MS,
            ),
            uc.CardSettings(brand_name="آوال نت", notice_text="برای تمدید با پشتیبانی در ارتباط باشید"),
        ),
    ]
    for fname, data, settings in samples:
        raw = uc.render_usage_card(data, settings=settings).getvalue()
        out_path = ARTIFACTS_DIR / fname
        out_path.write_bytes(raw)
        assert out_path.exists() and out_path.stat().st_size > 10_000
        _open_valid_image(out_path.read_bytes())


# ── Telegram Handler & Web Panel Integration Tests ───────────────────────────


@pytest.fixture()
def bot_env(tmp_path, monkeypatch):
    db_path = tmp_path / "usage_card_bot.db"
    monkeypatch.setenv("BOT_TOKEN", "123456:TESTTOKENUSAGECARD")
    monkeypatch.setenv("ADMIN_IDS", "999001")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "testpass")
    import bot as bot_mod

    monkeypatch.setattr(bot_mod, "DATABASE_FILE", str(db_path))
    bot_mod.init_database()
    bot_mod.WEB_SESSIONS.clear()
    bot_mod.usage_card_mod.clear_usage_card_cache()
    if hasattr(bot_mod, "clear_vpn_name_cache"):
        bot_mod.clear_vpn_name_cache()
    return bot_mod


def _seed_order(bot_mod, telegram_id: int = 5001, sub_url: str = "https://sub.example.com/s/abc123") -> int:
    conn = bot_mod.get_db()
    try:
        now = bot_mod.now_text()
        cur = conn.execute(
            "INSERT INTO xui_panels (name, base_url, api_token, panel_type, subscription_url, active, created_at) "
            "VALUES ('P1', 'https://panel.example.com', 'tok', 'xui', 'https://sub.example.com', 1, ?)",
            (now,),
        )
        panel_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO categories (name, panel_id, active, created_at) VALUES ('Cat1', ?, 1, ?)",
            (panel_id, now),
        )
        cat_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO products (category_id, name, volume_gb, duration_days, price, sort_order, active, created_at) "
            "VALUES (?, 'بسته ۵۰ گیگ', 50, 30, 120000, 0, 1, ?)",
            (cat_id, now),
        )
        prod_id = cur.lastrowid
        cur = conn.execute(
            """
            INSERT INTO orders (
                telegram_id, product_id, amount, status, xui_email,
                subscription_url, delivered_config, created_at, expires_at, approved_at
            ) VALUES (?, ?, 120000, 'approved', 'mahdi_vip', ?, ?, ?, ?, ?)
            """,
            (telegram_id, prod_id, sub_url, sub_url, now, now, now),
        )
        order_id = cur.lastrowid
        conn.commit()
        return int(order_id)
    finally:
        conn.close()


def _make_callback(bot_mod, data: str, user_id: int = 5001, has_photo: bool = False):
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


def test_telegram_usage_card_photo_buttons_refresh_and_qr(bot_env, monkeypatch):
    order_id = _seed_order(bot_env, telegram_id=5001)
    sample_traffic = {
        "up": 2 * GB,
        "down": 10.5 * GB,
        "total": 50 * GB,
        "expiryTime": int(time.time() * 1000) + 25 * 86_400_000,
        "enable": True,
    }

    class _FakePanel:
        async def get_traffic(self, email):
            return sample_traffic

    monkeypatch.setattr(bot_env, "panel_client", lambda row: _FakePanel())

    cb = _make_callback(bot_env, f"subscription_traffic:{order_id}", user_id=5001)
    asyncio.run(bot_env.subscription_traffic_callback(cb))

    cb.message.answer_photo.assert_awaited_once()
    kwargs = cb.message.answer_photo.await_args.kwargs
    markup = kwargs["reply_markup"]
    flat_btns = [b for row in markup.inline_keyboard for b in row]
    # CopyTextButton for short URL (<256 chars)
    copy_btns = [b for b in flat_btns if b.copy_text is not None]
    assert len(copy_btns) == 1
    assert copy_btns[0].copy_text.text == "https://sub.example.com/s/abc123"
    assert any(b.callback_data == f"sub_qr:{order_id}" for b in flat_btns)
    assert any(b.callback_data == f"sub_refresh:{order_id}" for b in flat_btns)
    assert any(b.callback_data == f"sub_renew:{order_id}" for b in flat_btns)

    # Refresh uses edit_message_media when message has a photo
    cb_ref = _make_callback(bot_env, f"sub_refresh:{order_id}", user_id=5001, has_photo=True)
    asyncio.run(bot_env.subscription_refresh_callback(cb_ref))
    cb_ref.message.edit_media.assert_awaited_once()

    # QR button sends a valid PNG photo
    cb_qr = _make_callback(bot_env, f"sub_qr:{order_id}", user_id=5001)
    asyncio.run(bot_env.subscription_qr_callback(cb_qr))
    cb_qr.message.answer_photo.assert_awaited_once()


def test_telegram_usage_card_long_url_copy_fallback_and_render_fallback(bot_env, monkeypatch):
    long_url = "https://sub.example.com/s/" + ("x" * 300)
    order_id = _seed_order(bot_env, telegram_id=5002, sub_url=long_url)
    sample_traffic = {
        "up": 1 * GB,
        "down": 1 * GB,
        "total": 10 * GB,
        "expiryTime": 0,
        "enable": True,
    }

    class _FakePanel:
        async def get_traffic(self, email):
            return sample_traffic

    monkeypatch.setattr(bot_env, "panel_client", lambda row: _FakePanel())

    # Long URL (>256) falls back to callback_data sub_copy:<id> instead of invalid CopyTextButton
    kb = bot_env._usage_card_keyboard(order_id, long_url)
    flat = [b for row in kb.inline_keyboard for b in row]
    assert all(b.copy_text is None for b in flat)
    assert any(b.callback_data == f"sub_copy:{order_id}" for b in flat)

    cb_copy = _make_callback(bot_env, f"sub_copy:{order_id}", user_id=5002)
    asyncio.run(bot_env.subscription_copy_callback(cb_copy))
    cb_copy.message.answer.assert_awaited_once()
    assert long_url in cb_copy.message.answer.await_args.args[0]

    # Graceful text fallback if renderer throws
    monkeypatch.setattr(
        bot_env.usage_card_mod,
        "render_usage_card_async",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    cb = _make_callback(bot_env, f"subscription_traffic:{order_id}", user_id=5002)
    asyncio.run(bot_env.subscription_traffic_callback(cb))
    cb.message.answer_photo.assert_not_awaited()
    cb.message.answer.assert_awaited_once()
    assert "وضعیت اشتراک" in cb.message.answer.await_args.args[0]


def test_web_panel_usage_card_settings_and_live_preview(bot_env):
    from fastapi.testclient import TestClient

    client = TestClient(bot_env.app)
    r = client.post("/admin/login", data={"password": "testpass"}, follow_redirects=False)
    assert r.status_code == 303

    # Settings page renders
    page = client.get("/admin?section=usage_card")
    assert page.status_code == 200
    assert "تنظیمات تصویر کارت مصرف اشتراک" in page.text
    assert "/admin/usage-card/preview.png" in page.text

    # Live preview returns a valid PNG image
    prev = client.get("/admin/usage-card/preview.png?digits=fa&notice_text=تست+زنده")
    assert prev.status_code == 200
    assert prev.headers["content-type"] in ("image/png", "image/jpeg")
    _open_valid_image(prev.content)

    # Save settings persists to DB
    sess_token = client.cookies.get(bot_env.WEB_SESSION_COOKIE)
    csrf_token = bot_env.WEB_SESSIONS[sess_token]["csrf"]
    save = client.post(
        "/admin/usage-card/save",
        data={
            "enabled": "1",
            "notice_text": "بنر جدید تست",
            "brand_name": "برند تست",
            "show_logo": "1",
            "show_lang_chip": "1",
            "digits": "en",
            "calendar": "gregorian",
            "accent_color": "#22d3ee",
        },
        headers={"X-CSRF-Token": csrf_token},
        follow_redirects=False,
    )
    assert save.status_code == 303
    loaded, ver = uc.load_card_settings_from_db(bot_env.get_bot_setting, bot_env.brand_name)
    assert ver and ver != "1"
    assert loaded.notice_text == "بنر جدید تست"
    assert loaded.brand_name == "برند تست"
    assert loaded.brand_is_explicit is True
    assert loaded.show_lang_chip is True
    assert loaded.digits == "en"
    assert loaded.calendar == "gregorian"
    assert loaded.accent_color == "#22d3ee"


def test_web_panel_usage_card_logo_upload_serve_and_delete(bot_env, tmp_path):
    from fastapi.testclient import TestClient

    # Point DATABASE_FILE into an isolated data dir so uploaded logos never touch the repo
    persist_dir = tmp_path / "railway_data"
    persist_dir.mkdir()
    db_file = persist_dir / "bot.db"
    bot_env.DATABASE_FILE = str(db_file)
    bot_env.init_database()
    bot_env.WEB_SESSIONS.clear()
    bot_env.usage_card_mod.clear_usage_card_cache()

    client = TestClient(bot_env.app)
    r = client.post("/admin/login", data={"password": "testpass"}, follow_redirects=False)
    assert r.status_code == 303
    sess_token = client.cookies.get(bot_env.WEB_SESSION_COOKIE)
    csrf_token = bot_env.WEB_SESSIONS[sess_token]["csrf"]

    # Initially no custom logo uploaded
    assert client.get("/admin/usage-card/logo").status_code == 404

    # Build a real valid PNG in memory
    logo_buf = io.BytesIO()
    Image.new("RGBA", (64, 64), (56, 232, 255, 255)).save(logo_buf, "PNG")
    logo_bytes = logo_buf.getvalue()

    # Upload custom logo + configurable top-right brand name via multipart form
    save = client.post(
        "/admin/usage-card/save",
        data={
            "enabled": "1",
            "notice_text": "روزانه آپدیت می‌شود",
            "brand_name": "آکوا وی‌پی‌ان",
            "show_logo": "1",
            "show_lang_chip": "0",
            "digits": "fa",
            "calendar": "jalali",
            "accent_color": "",
            "csrf_token": csrf_token,
        },
        files={"logo_file": ("my_brand.png", logo_bytes, "image/png")},
        follow_redirects=False,
    )
    assert save.status_code == 303
    saved_logo = persist_dir / "usage_card_logo.png"
    assert saved_logo.is_file()
    assert saved_logo.read_bytes() == logo_bytes

    # Settings loader picks up the persisted custom logo path & top-right brand name
    loaded, _ = uc.load_card_settings_from_db(bot_env.get_bot_setting)
    assert loaded.brand_name == "آکوا وی‌پی‌ان"
    assert loaded.brand_is_explicit is True
    assert loaded.logo_path == str(saved_logo)

    # Logo endpoint serves the uploaded logo and preview renders cleanly
    logo_res = client.get("/admin/usage-card/logo")
    assert logo_res.status_code == 200
    assert logo_res.headers["content-type"].startswith("image/png")
    assert logo_res.content == logo_bytes

    prev = client.get("/admin/usage-card/preview.png")
    assert prev.status_code == 200
    _open_valid_image(prev.content)

    # Reject spoofed/invalid upload without overwriting the valid saved logo
    bad_save = client.post(
        "/admin/usage-card/save",
        data={"enabled": "1", "brand_name": "آکوا وی‌پی‌ان", "csrf_token": csrf_token},
        files={"logo_file": ("evil.png", b"not-a-real-image", "image/png")},
        follow_redirects=False,
    )
    assert bad_save.status_code == 303
    assert saved_logo.read_bytes() == logo_bytes

    # Delete custom logo using only multipart csrf_token (same as browser form submission, no X-CSRF-Token header)
    del_res = client.post(
        "/admin/usage-card/logo/delete",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert del_res.status_code == 303
    assert not saved_logo.exists()
    assert client.get("/admin/usage-card/logo").status_code == 404
    loaded_after, _ = uc.load_card_settings_from_db(bot_env.get_bot_setting)
    assert loaded_after.logo_path is None


def test_usage_card_cache_invalidates_on_logo_change_and_settings_version(tmp_path):
    uc.clear_usage_card_cache()
    logo1 = tmp_path / "logo1.png"
    logo2 = tmp_path / "logo2.png"
    Image.new("RGBA", (32, 32), (255, 0, 0, 255)).save(logo1, "PNG")
    Image.new("RGBA", (32, 32), (0, 255, 0, 255)).save(logo2, "PNG")
    data = uc.UsageCardData(
        config_id=303,
        username="logo_cache_user",
        used_bytes=5.0 * GB,
        total_bytes=20.0 * GB,
        expiry_ms=FIXED_NOW_MS + 10 * 86_400_000,
        status="active",
        now_ms=FIXED_NOW_MS,
    )
    s1 = uc.CardSettings(brand_name="BrandA", logo_path=str(logo1))
    s2 = uc.CardSettings(brand_name="BrandA", logo_path=str(logo2))
    b1, fmt1, k1 = uc.render_usage_card_cached(data, settings=s1, settings_version="v1")
    b2, fmt2, k2 = uc.render_usage_card_cached(data, settings=s2, settings_version="v1")
    assert k1 != k2
    assert fmt1 in ("png", "jpeg") and fmt2 in ("png", "jpeg")
    assert b1 != b2
    b3, _, k3 = uc.render_usage_card_cached(data, settings=s1, settings_version="v2")
    assert k3 != k1
    uc.clear_usage_card_cache()
