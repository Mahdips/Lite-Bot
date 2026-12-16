"""Audit tests for the redesigned glassmorphic admin web panel (Feature 4).

Covers:
- Real-session CSRF protection (form token, X-CSRF-Token header, cross-origin rejection)
- Secure cookie flag under HTTPS / X-Forwarded-Proto
- Security headers (nosniff, DENY, Referrer-Policy, no-store)
- Local Vazirmatn font serving + path-traversal rejection + zero Google Fonts CDN calls
- Safe 404 / 500 error pages with no traceback leakage
- Atomic balance adjustments via adjust_balance + wallet_transactions audit trail
- Atomic database restore with integrity_check and safety backup
- Reflected XSS protection in /admin/backups?flash=... and DOM XSS fixes in JS
- Open-redirect hardening on /admin/toggle-theme
- Runtime config optional field clearing without wiping brand_name
- Orders section, search & pagination on users/products/orders, dashboard recent orders
- Concurrent non-blocking panel_server_status_async
"""

import asyncio
import os
import re
import sqlite3
import time
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("REQUIRED_CHANNEL", "")

import pytest
from fastapi.testclient import TestClient

import bot


@pytest.fixture
def audit_env(tmp_path, monkeypatch):
    db_path = tmp_path / "audit.db"
    monkeypatch.setattr(bot, "DATABASE_FILE", db_path)
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "audit-pass-123")
    monkeypatch.delenv("WEB_COOKIE_SECURE", raising=False)
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot._LOGIN_ATTEMPTS.clear()
    bot._PANEL_STATUS_CACHE = None
    client = TestClient(bot.app)
    yield client, db_path
    bot.WEB_SESSIONS.clear()
    bot._LOGIN_ATTEMPTS.clear()
    bot._PANEL_STATUS_CACHE = None


def _login_real(client: TestClient, password: str = "audit-pass-123", headers: dict | None = None):
    res = client.post(
        "/admin/login",
        data={"password": password},
        headers=headers or {},
        follow_redirects=False,
    )
    assert res.status_code == 303
    token = client.cookies.get(bot.WEB_SESSION_COOKIE)
    assert token and token in bot.WEB_SESSIONS
    csrf = bot.WEB_SESSIONS[token]["csrf"]
    assert csrf
    return csrf


# ── 1. CSRF protection on real sessions ──────────────────────────────────────


def test_real_session_csrf_enforcement(audit_env):
    client, _ = audit_env
    csrf = _login_real(client)

    # Dashboard renders meta tag and hidden input inside POST forms
    dash = client.get("/admin")
    assert dash.status_code == 200
    assert f'<meta name="csrf-token" content="{csrf}">' in dash.text
    assert f'name="csrf_token" value="{csrf}"' in dash.text

    # Missing token -> 403
    r_no_tok = client.post(
        "/admin/runtime/config",
        data={"brand_name": "تست"},
        follow_redirects=False,
    )
    assert r_no_tok.status_code == 403
    assert "CSRF" in r_no_tok.text

    # Wrong token -> 403
    r_bad_tok = client.post(
        "/admin/runtime/config",
        data={"brand_name": "تست", "csrf_token": "wrong-token"},
        follow_redirects=False,
    )
    assert r_bad_tok.status_code == 403

    # Cross-site Origin or Sec-Fetch-Site rejected even with valid token -> 403
    r_cross_origin = client.post(
        "/admin/runtime/config",
        data={"brand_name": "تست"},
        headers={"X-CSRF-Token": csrf, "Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert r_cross_origin.status_code == 403

    r_cross_sfs = client.post(
        "/admin/runtime/config",
        data={"brand_name": "تست"},
        headers={"X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
        follow_redirects=False,
    )
    assert r_cross_sfs.status_code == 403

    # Valid token in form body -> 303
    r_form_ok = client.post(
        "/admin/runtime/config",
        data={"brand_name": "برند فرم", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_form_ok.status_code == 303
    assert bot.brand_name() == "برند فرم"

    # Valid token in X-CSRF-Token header -> 303
    r_hdr_ok = client.post(
        "/admin/runtime/config",
        data={"brand_name": "برند هدر"},
        headers={"X-CSRF-Token": csrf},
        follow_redirects=False,
    )
    assert r_hdr_ok.status_code == 303
    assert bot.brand_name() == "برند هدر"


# ── 1b. Saving behind an HTTPS-terminating proxy (Railway) ───────────────────
#
# Railway terminates TLS at its edge and speaks plain HTTP to uvicorn, so the
# app sees scheme=http while the browser sends Origin/Referer on https://.
# Every authenticated POST used to be rejected with 403 "CSRF" before reaching
# its handler. Only X-Forwarded-Proto/Host from the proxy may rebuild the public
# origin; the cross-site checks stay strict.

RAILWAY_HEADERS = {
    "Host": "lite-bot-production.up.railway.app",
    "X-Forwarded-Proto": "https",
    "X-Forwarded-Host": "lite-bot-production.up.railway.app",
    "Origin": "https://lite-bot-production.up.railway.app",
    "Referer": "https://lite-bot-production.up.railway.app/admin?section=usage_card",
    "Sec-Fetch-Site": "same-origin",
}


def _login_behind_proxy(client: TestClient) -> str:
    res = client.post(
        "/admin/login",
        data={"password": "audit-pass-123"},
        headers={**RAILWAY_HEADERS, "Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    # the session cookie must carry Secure, otherwise the browser drops it on https
    assert "secure" in res.headers.get("set-cookie", "").lower()
    token = client.cookies.get(bot.WEB_SESSION_COOKIE)
    assert token and token in bot.WEB_SESSIONS
    return bot.WEB_SESSIONS[token]["csrf"]


def test_save_forms_work_behind_https_proxy(audit_env):
    client, _ = audit_env
    csrf = _login_behind_proxy(client)

    # Browser on HTTPS sends Sec-Fetch-Site: same-origin + Origin/Referer on https://<public>.
    # Use base_url="https://testserver" on a fresh client so httpx sends the Secure cookie
    # on every request (matching real browsers on https://*.up.railway.app).
    with TestClient(bot.app, base_url="https://testserver") as https_client:
        https_client.cookies.set(bot.WEB_SESSION_COOKIE, client.cookies.get(bot.WEB_SESSION_COOKIE))

        # Missing Sec-Fetch-Site still checks Origin/Referer (ensuring we don't pass by accident
        # if Sec-Fetch-Site were missing or checked alone).
        # 1. Usage card save via form body csrf_token behind Railway proxy
        r_card = https_client.post(
            "/admin/usage-card/save",
            data={"enabled": "1", "notice_text": "پشت پروکسی", "csrf_token": csrf},
            headers=RAILWAY_HEADERS,
            follow_redirects=False,
        )
        assert r_card.status_code == 303, r_card.text[:300]
        assert "usage_card" in r_card.headers["location"]
        assert bot.get_bot_setting("usage_card_notice_text", "") == "پشت پروکسی"

        # 2. Mandatory membership global toggle behind Railway proxy
        r_channels = https_client.post(
            "/admin/channels/global",
            data={"enabled": "1", "cache_ttl": "60", "csrf_token": csrf},
            headers=RAILWAY_HEADERS,
            follow_redirects=False,
        )
        assert r_channels.status_code == 303, r_channels.text[:300]
        assert "channels" in r_channels.headers["location"]

        # 3. Runtime config save behind Railway proxy
        r_runtime = https_client.post(
            "/admin/runtime/config",
            data={"brand_name": "برند پروکسی", "csrf_token": csrf},
            headers=RAILWAY_HEADERS,
            follow_redirects=False,
        )
        assert r_runtime.status_code == 303, r_runtime.text[:300]
        assert bot.brand_name() == "برند پروکسی"

        # 4. Works when proxy sends X-Forwarded-Proto: https + Host (without X-Forwarded-Host)
        no_fwd_host = {k: v for k, v in RAILWAY_HEADERS.items() if k != "X-Forwarded-Host"}
        r_no_fhost = https_client.post(
            "/admin/runtime/config",
            data={"brand_name": "برند بدون فوروارد هاست", "csrf_token": csrf},
            headers=no_fwd_host,
            follow_redirects=False,
        )
        assert r_no_fhost.status_code == 303, r_no_fhost.text[:300]
        assert bot.brand_name() == "برند بدون فوروارد هاست"

        # 5. X-CSRF-Token header (fetch wrapper) behind Railway proxy
        r_hdr = https_client.post(
            "/admin/runtime/config",
            data={"brand_name": "برند هدر پروکسی"},
            headers={**RAILWAY_HEADERS, "X-CSRF-Token": csrf},
            follow_redirects=False,
        )
        assert r_hdr.status_code == 303, r_hdr.text[:300]
        assert bot.brand_name() == "برند هدر پروکسی"

        # 6. Multipart form upload with csrf_token in body (no X-CSRF-Token header)
        r_mp = https_client.post(
            "/admin/backups/upload",
            data={"csrf_token": csrf},
            files={"file": ("bad.txt", b"not-a-db", "text/plain")},
            headers=RAILWAY_HEADERS,
            follow_redirects=False,
        )
        assert r_mp.status_code == 303, r_mp.text[:300]
        assert "/admin/backups" in r_mp.headers["location"]

        # 7. Cross-site Origin is still rejected even behind proxy
        r_cross = https_client.post(
            "/admin/usage-card/save",
            data={"enabled": "1", "csrf_token": csrf},
            headers={**RAILWAY_HEADERS, "Origin": "https://evil.example"},
            follow_redirects=False,
        )
        assert r_cross.status_code == 403

        # 8. Cross-site Referer is still rejected even behind proxy
        r_bad_ref = https_client.post(
            "/admin/usage-card/save",
            data={"enabled": "1", "csrf_token": csrf},
            headers={**RAILWAY_HEADERS, "Referer": "https://evil.example/attack"},
            follow_redirects=False,
        )
        assert r_bad_ref.status_code == 403

        # 9. Plain HTTP origin against HTTPS proxy is rejected
        r_http_origin = https_client.post(
            "/admin/usage-card/save",
            data={"enabled": "1", "csrf_token": csrf},
            headers={**RAILWAY_HEADERS, "Origin": "http://lite-bot-production.up.railway.app"},
            follow_redirects=False,
        )
        assert r_http_origin.status_code == 403

        # 10. Preview JS must not include csrf_token in preview.png query string
        uc_page = https_client.get("/admin?section=usage_card")
        assert uc_page.status_code == 200
        assert "k!=='csrf_token'" in uc_page.text

    # Direct http (non-proxy) request carrying the session cookie and claiming an https origin is rejected
    sess_tok = client.cookies.get(bot.WEB_SESSION_COOKIE)
    with TestClient(bot.app, base_url="http://testserver") as plain_http:
        plain_http.cookies.set(bot.WEB_SESSION_COOKIE, sess_tok)
        r_mixed = plain_http.post(
            "/admin/runtime/config",
            data={"brand_name": "x", "csrf_token": csrf},
            headers={
                "Host": "testserver",
                "Origin": "https://testserver",
                "Referer": "https://testserver/admin",
                "Sec-Fetch-Site": "same-origin",
            },
            follow_redirects=False,
        )
        assert r_mixed.status_code == 403
        assert bot.brand_name() != "x"


def test_csrf_rejects_forged_forwarded_host(audit_env):
    """A mismatched or malformed X-Forwarded-Host must never pass CSRF."""
    client, _ = audit_env
    csrf = _login_behind_proxy(client)
    with TestClient(bot.app, base_url="https://testserver") as https_client:
        https_client.cookies.set(bot.WEB_SESSION_COOKIE, client.cookies.get(bot.WEB_SESSION_COOKIE))
        r = https_client.post(
            "/admin/runtime/config",
            data={"brand_name": "x", "csrf_token": csrf},
            headers={**RAILWAY_HEADERS, "X-Forwarded-Host": "evil.example"},
            follow_redirects=False,
        )
        assert r.status_code == 403
        assert bot.brand_name() != "x"

        r_bad_chars = https_client.post(
            "/admin/runtime/config",
            data={"brand_name": "x", "csrf_token": csrf},
            headers={**RAILWAY_HEADERS, "X-Forwarded-Host": "lite-bot-production.up.railway.app/evil"},
            follow_redirects=False,
        )
        assert r_bad_chars.status_code == 403
        assert bot.brand_name() != "x"


# ── 2. Secure cookie behind HTTPS proxy & security headers ───────────────────


def test_secure_cookie_and_security_headers(audit_env):
    client, _ = audit_env
    res_https = client.post(
        "/admin/login",
        data={"password": "audit-pass-123"},
        headers={"X-Forwarded-Proto": "https"},
        follow_redirects=False,
    )
    assert res_https.status_code == 303
    set_cookie = res_https.headers.get("set-cookie", "")
    assert "secure" in set_cookie.lower()
    assert "httponly" in set_cookie.lower()
    assert "samesite=strict" in set_cookie.lower()

    dash = client.get("/admin")
    assert dash.headers.get("x-content-type-options") == "nosniff"
    assert dash.headers.get("x-frame-options") == "DENY"
    assert dash.headers.get("referrer-policy") == "same-origin"
    assert "no-store" in dash.headers.get("cache-control", "")


# ── 3. Local Vazirmatn font route & no external Google Fonts ─────────────────


def test_local_fonts_served_and_traversal_blocked(audit_env):
    client, _ = audit_env

    r_reg = client.get("/assets/fonts/Vazirmatn-Regular.ttf")
    assert r_reg.status_code == 200
    assert len(r_reg.content) > 10_000
    assert "max-age=86400" in r_reg.headers.get("cache-control", "")

    r_bold = client.get("/assets/fonts/Vazirmatn-Bold.ttf")
    assert r_bold.status_code == 200
    assert len(r_bold.content) > 10_000

    assert client.get("/assets/fonts/not-allowed.ttf").status_code == 404
    assert client.get("/assets/fonts/..%2Fbot.py").status_code == 404

    # Neither login page nor admin page references Google Fonts CDN
    login_html = client.get("/admin").text
    assert "fonts.googleapis.com" not in login_html
    assert "fonts.gstatic.com" not in login_html
    assert "/assets/fonts/Vazirmatn-Regular.ttf" in login_html

    _login_real(client)
    admin_html = client.get("/admin").text
    assert "fonts.googleapis.com" not in admin_html
    assert "fonts.gstatic.com" not in admin_html
    assert "/assets/fonts/Vazirmatn-Regular.ttf" in admin_html


# ── 4. Safe 404 and 500 error pages (no traceback leak) ──────────────────────


def test_safe_404_and_500_pages(audit_env, monkeypatch):
    client, _ = audit_env
    _login_real(client)

    r_404 = client.get("/admin/this-route-does-not-exist")
    assert r_404.status_code == 404
    assert "یافت نشد" in r_404.text or "پیدا نشد" in r_404.text
    assert "Traceback" not in r_404.text

    # Trigger an unhandled error inside an admin route
    def _boom(*args, **kwargs):
        raise RuntimeError("SECRET_INTERNAL_STACK_DETAIL_999")

    monkeypatch.setattr(bot, "sales_last_days", _boom)
    client_no_raise = TestClient(bot.app, raise_server_exceptions=False)
    client_no_raise.cookies.update(client.cookies)
    r_500 = client_no_raise.get("/admin")
    assert r_500.status_code == 500
    assert "SECRET_INTERNAL_STACK_DETAIL_999" not in r_500.text
    assert "Traceback" not in r_500.text
    assert "بازگشت" in r_500.text


# ── 5. Atomic balance adjustment via web panel ───────────────────────────────


def test_atomic_web_balance_adjustment(audit_env):
    client, _ = audit_env
    csrf = _login_real(client)
    bot.save_user(type("U", (), {"id": 7001, "username": "ali", "first_name": "علی"})())
    bot.adjust_balance(7001, 50_000, "topup", note="شارژ اولیه")

    # Deducting more than balance fails gracefully and keeps balance untouched
    r_over = client.post(
        "/admin/user/7001/balance",
        data={"amount": "-90000", "csrf_token": csrf},
    )
    assert r_over.status_code == 200
    assert "موجودی کافی نیست" in r_over.text
    assert bot.get_user(7001)["balance"] == 50_000

    # Zero adjustment rejected
    r_zero = client.post(
        "/admin/user/7001/balance",
        data={"amount": "0", "csrf_token": csrf},
    )
    assert r_zero.status_code == 200
    assert "غیرصفر" in r_zero.text

    # Valid deduction logs into wallet_transactions and updates balance
    r_ok = client.post(
        "/admin/user/7001/balance",
        data={"amount": "-20000", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    assert bot.get_user(7001)["balance"] == 30_000

    con = bot.get_db()
    try:
        tx = con.execute(
            "SELECT amount, type FROM wallet_transactions WHERE telegram_id=? ORDER BY id DESC LIMIT 1",
            (7001,),
        ).fetchone()
    finally:
        con.close()
    assert tx is not None
    assert float(tx["amount"]) == -20_000.0
    assert tx["type"] == "admin_adjust"


# ── 6. Atomic restore_database_from & /admin/backups XSS safety ──────────────


def test_backup_restore_integrity_and_xss(audit_env, tmp_path):
    client, db_path = audit_env
    _login_real(client)

    # Reflected XSS in /admin/backups?flash=... must be escaped inside unified layout
    r_xss = client.get("/admin/backups?flash=%3Cscript%3Ealert(1)%3C/script%3E")
    assert r_xss.status_code == 200
    assert "<script>alert(1)</script>" not in r_xss.text
    assert "user-chip" in r_xss.text  # rendered via unified web_render shell

    # Corrupt file must be rejected without touching the live database
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is definitely not sqlite")
    assert bot.restore_database_from(corrupt) is False
    assert bot.brand_name() != "برند بازیابی‌شده"

    # Valid backup with distinct data restores atomically and leaves a safety backup
    valid_bk = tmp_path / "good.db"
    src = sqlite3.connect(valid_bk)
    src_backup = sqlite3.connect(db_path)
    src_backup.backup(src)
    src_backup.close()
    src.execute(
        "INSERT INTO bot_settings (key, value, updated_at) VALUES ('brand_name', 'برند بازیابی‌شده', '2026-01-01') "
        "ON CONFLICT(key) DO UPDATE SET value='برند بازیابی‌شده'"
    )
    src.commit()
    src.close()

    assert bot.restore_database_from(valid_bk) is True
    assert bot.brand_name() == "برند بازیابی‌شده"
    backups_dir = db_path.parent / "backups"
    assert backups_dir.exists() and any(backups_dir.glob("pre_restore_*.db"))


# ── 7. Open-redirect hardening & runtime config field clearing ───────────────


def test_toggle_theme_blocks_open_redirect(audit_env):
    client, _ = audit_env
    _login_real(client)

    for bad in ("//evil.example", "/\\evil.example", "https://evil.example", "/admin/../evil"):
        r = client.get(f"/admin/toggle-theme?section={bad}", follow_redirects=False)
        assert r.status_code == 303
        loc = r.headers.get("location", "")
        if bad == "/admin/../evil":
            assert loc.startswith("/admin")
        else:
            assert loc == "/admin", f"unexpected redirect for {bad!r}: {loc!r}"


def test_runtime_config_clears_optional_fields_without_wiping_brand(audit_env):
    client, _ = audit_env
    csrf = _login_real(client)
    bot.set_bot_setting("brand_name", "برند اصلی")
    bot.set_bot_setting("support_username", "@old_support")
    bot.set_bot_setting("reseller_panel_text", "متن قدیمی")

    r = client.post(
        "/admin/runtime/config",
        data={
            "brand_name": "",
            "support_id": "",
            "reseller_panel_text": "",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert bot.brand_name() == "برند اصلی"
    assert bot.get_bot_setting("reseller_panel_text", "") == ""


# ── 8. Orders section, search & pagination across users/products/orders ──────


def test_orders_users_products_pagination_and_search(audit_env):
    client, _ = audit_env
    csrf = _login_real(client)

    panel_id = bot.create_xui_panel("P1", "https://p1.example", "tok", "https://sub.example/{sub_id}")
    cat_id = bot.create_category("VIP", panel_id, [1])
    pids = [bot.create_product(f"پلن {i:02d}", 30, 10 + i, 50000 + i * 1000, cat_id) for i in range(1, 32)]

    con = bot.get_db()
    try:
        for i in range(1, 32):
            uid = 8000 + i
            con.execute(
                "INSERT INTO users (telegram_id, username, first_name, balance, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, f"user_{i:02d}", f"کاربر {i}", 1000 * i, "2026-01-01 10:00:00", "2026-01-01 10:00:00"),
            )
            st = "approved" if i % 3 == 0 else ("pending" if i % 3 == 1 else "rejected")
            con.execute(
                "INSERT INTO orders (telegram_id, product_id, amount, status, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, pids[i - 1], 50000 + i * 1000, st, f"2026-01-{(i % 28) + 1:02d} 12:00:00", "2026-02-01 12:00:00"),
            )
        con.commit()
    finally:
        con.close()

    # Users pagination & search
    u_p1 = client.get("/admin?section=users").text
    u_p2 = client.get("/admin?section=users&page=2").text
    assert "صفحه" in u_p1 and "user_31" in u_p1 and "user_01" in u_p2
    u_search = client.get("/admin?section=users&q=user_15").text
    assert "user_15" in u_search and "user_31" not in u_search

    # Products pagination & search
    p_p1 = client.get("/admin?section=products").text
    p_p2 = client.get("/admin?section=products&page=2").text
    assert "صفحه" in p_p1 and "پلن 31" in p_p1 and "پلن 01" in p_p2
    p_search = client.get("/admin?section=products&q=پلن+12").text
    assert "پلن 12" in p_search and "پلن 31" not in p_search

    # Orders section, status filter, search & pagination
    o_p1 = client.get("/admin?section=orders").text
    o_p2 = client.get("/admin?section=orders&page=2").text
    assert "صفحه" in o_p1 and "سفارش" in o_p1 and "user_01" in o_p2
    o_approved = client.get("/admin?section=orders&status=approved").text
    assert "pill ok" in o_approved and "pill bad" not in o_approved
    o_search = client.get("/admin?section=orders&q=user_05").text
    assert "user_05" in o_search and "user_31" not in o_search

    # Dashboard shows recent orders widget
    dash = client.get("/admin").text
    assert "آخرین سفارش‌ها" in dash
    assert "/admin?section=orders" in dash


# ── 9. Non-blocking concurrent panel_server_status_async ─────────────────────


def test_panel_server_status_async_runs_concurrently(audit_env, monkeypatch):
    bot.create_xui_panel("S1", "https://s1.example", "tok1", "https://sub1.example/{sub_id}")
    bot.create_xui_panel("S2", "https://s2.example", "tok2", "https://sub2.example/{sub_id}")
    bot._PANEL_STATUS_CACHE = None

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            await asyncio.sleep(0.15)
            return type("Resp", (), {"status_code": 200 if "s1" in url else 503})()

    monkeypatch.setattr(bot.httpx, "AsyncClient", _FakeAsyncClient)

    async def _run():
        t0 = time.perf_counter()
        res = await bot.panel_server_status_async(timeout=2.0)
        elapsed = time.perf_counter() - t0
        return res, elapsed

    res, elapsed = asyncio.run(_run())
    assert len(res) == 2
    assert res[0]["alive"] is True
    assert res[1]["alive"] is False
    # Two 0.15s probes in parallel should complete well under sequential 0.30s
    assert elapsed < 0.28


# ── 10. JS DOM XSS hardening checks ──────────────────────────────────────────


def test_usage_card_uses_raqm_native_rtl_without_double_shaping():
    import usage_card as uc

    assert uc._HAS_RAQM is True
    # Logical Persian must NOT be pre-reversed or converted to Presentation Forms when Raqm is active
    assert uc.shape_rtl("گیگ باقی‌مانده") == "گیگ باقی‌مانده"
    assert uc.shape_rtl("مصرف‌شده") == "مصرف‌شده"
    assert uc._text_kwargs("گیگ باقی‌مانده") == {"direction": "rtl", "language": "fa"}
    assert uc._text_kwargs("37.5") == {}


def test_js_dom_xss_hardening(audit_env):
    assert "msg.textContent=String(message)" in bot.WEB_ADMIN_JS
    assert "initCsrfFetch" in bot.WEB_ADMIN_JS
    assert "initDoubleSubmitGuard" in bot.WEB_ADMIN_JS
    source = Path(bot.__file__).read_text(encoding="utf-8")
    assert "box.innerHTML=d.items.map" not in source
