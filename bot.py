import os
import logging
import html
import asyncio
from contextlib import asynccontextmanager
import sqlite3
import json
import base64
import math
import time
import re
import secrets
import uuid
import hmac
import hashlib
import socket
import subprocess
import weakref
# System service operations are delegated to the fixed helper; no arbitrary commands are accepted.
from urllib.parse import quote, urlsplit, urlunsplit
from io import BytesIO
from pathlib import Path
from datetime import datetime, timedelta

import httpx
import qrcode

from pathlib import Path
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    BotCommand,
    Message,
    CallbackQuery,
    KeyboardButton,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    FSInputFile,
    BufferedInputFile,
    CopyTextButton,
    InputMediaPhoto,
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, Response
from jinja2 import Environment
from starlette.exceptions import HTTPException as StarletteHTTPException
from aiogram.fsm.storage.memory import MemoryStorage

from admin_control import (
    SERVICE_NAMES,
    build_service_command,
    update_env_file,
    validate_config_updates,
    validate_gateway_card,
)
from texts import TEXTS as CENTRAL_TEXTS, t as tr
import membership as membership_mod
import discounts as discounts_mod
import usage_card as usage_card_mod

logger = logging.getLogger("litebot")
from membership import (
    SETTING_ENABLED as MEMBERSHIP_ENABLED_KEY,
    SETTING_CACHE_TTL as MEMBERSHIP_CACHE_TTL_KEY,
    MembershipCache,
    alert_rate_limiter,
    build_channel_button_label,
    check_user_membership,
    format_fail_open_alert,
    get_channel_url,
    get_membership_alert_cooldown,
    get_membership_cache_ttl,
    is_membership_globally_enabled,
    membership_cache,
    normalize_channel_input,
    resolve_callback_action,
    resolve_message_action,
    validate_channel_input,
    verify_bot_is_channel_admin,
)

BASE_DIR = Path(__file__).parent
# On Railway the /app tree is rebuilt on every redeploy, so persisted settings
# (token/password edits made from the web panel) must live on the volume next
# to the database. On the VPS edition there is no DATABASE_FILE env var, so
# the classic ./app.env location is kept.
_persist_dir = Path(os.getenv("DATABASE_FILE", str(BASE_DIR / "bot.db"))).parent
ENV_FILE = (_persist_dir / ".env") if os.getenv("DATABASE_FILE") else (BASE_DIR / ".env")
load_dotenv(ENV_FILE)

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    init_database()
    yield


app = FastAPI(title="Lite Admin", lifespan=_lifespan)


@app.middleware("http")
async def no_cache_for_admin_pages(request, call_next):
    """Admin pages are rendered per request and change with every setting: a
    browser must never show a stored copy after an update. Only HTML pages are
    marked; downloads (backups) and redirects keep their normal handling.
    Also enforces CSRF protection on authenticated admin POST requests and
    adds baseline security headers."""
    path = request.url.path or ""
    method = request.method.upper()
    if (
        method == "POST"
        and path.startswith("/admin")
        and path != "/admin/login"
        and web_guard(request)
    ):
        ok_csrf = await _verify_csrf(request)
        if not ok_csrf:
            return HTMLResponse(
                _render_error_page(
                    403,
                    "درخواست نامعتبر (CSRF)",
                    tr("web_err_csrf"),
                ),
                status_code=403,
            )
    response = await call_next(request)
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


WEB_SESSION_COOKIE = "lite_web_session"
WEB_SESSIONS = {}

# Failed login attempts are throttled per client IP: after
# LOGIN_MAX_ATTEMPTS failures the IP waits LOGIN_LOCKOUT_SECONDS, even with
# the correct password.
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 300
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}


def _is_https_request(request) -> bool:
    if os.getenv("WEB_COOKIE_SECURE", "0") == "1":
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return getattr(getattr(request, "url", None), "scheme", "") == "https"


def _get_csrf_token(request) -> str:
    token = request.cookies.get(WEB_SESSION_COOKIE)
    record = WEB_SESSIONS.get(token)
    if not isinstance(record, dict):
        return ""
    csrf = record.get("csrf")
    if not csrf:
        csrf = secrets.token_urlsafe(24)
        record["csrf"] = csrf
    return csrf


def _safe_compare(a: str, b: str) -> bool:
    try:
        return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except Exception:
        return False


def _extract_csrf_from_raw_body(content_type: str, raw_body: bytes) -> str:
    if not raw_body:
        return ""
    ct = (content_type or "").lower()
    if "application/x-www-form-urlencoded" in ct:
        try:
            from urllib.parse import parse_qs

            parsed = parse_qs(raw_body.decode("utf-8", errors="ignore"), keep_blank_values=False)
            vals = parsed.get("csrf_token") or []
            return str(vals[0]).strip() if vals else ""
        except Exception:
            return ""
    if "multipart/form-data" in ct:
        try:
            match = re.search(
                rb'name=["\']csrf_token["\']\r?\n\r?\n([^\r\n]+)',
                raw_body,
            )
            if match:
                return match.group(1).decode("utf-8", errors="ignore").strip()
        except Exception:
            return ""
    return ""


def _normalize_origin(scheme: str, host: str) -> str:
    scheme_l = (scheme or "").strip().lower()
    host_l = (host or "").strip().lower()
    if scheme_l == "https" and host_l.endswith(":443"):
        host_l = host_l[:-4]
    elif scheme_l == "http" and host_l.endswith(":80"):
        host_l = host_l[:-3]
    return f"{scheme_l}://{host_l}"


def _expected_request_origin(request) -> str:
    """Rebuild the browser-facing origin (scheme://host[:port]).

    Behind an HTTPS-terminating reverse proxy (Railway, Nginx, Cloudflare),
    uvicorn receives plain HTTP while the browser sends Origin/Referer on
    https://. Prefer X-Forwarded-Proto and X-Forwarded-Host (first hop) over
    the raw ASGI scheme/netloc, falling back to Host and request.url.
    """
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if fwd_proto in ("http", "https"):
        scheme = fwd_proto
    else:
        scheme = (getattr(getattr(request, "url", None), "scheme", "") or "http").lower()

    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip().lower()
    raw_host = (request.headers.get("host") or "").strip().lower()
    netloc = (
        getattr(getattr(request, "url", None), "netloc", "") or ""
    ).strip().lower()
    host = fwd_host or raw_host or netloc
    if not host or any(ch in host for ch in ("/", "\\", "@", "?", "#", " ", "\t", "\r", "\n")):
        return ""
    return _normalize_origin(scheme, host)


async def _verify_csrf(request) -> bool:
    token = request.cookies.get(WEB_SESSION_COOKIE)
    record = WEB_SESSIONS.get(token)
    if not isinstance(record, dict):
        return False
    # 1. A cross-site browser request is rejected no matter what it carries.
    sfs = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sfs and sfs not in ("same-origin", "none"):
        return False
    expected_origin = _expected_request_origin(request)
    if not expected_origin:
        return False
    origin = (request.headers.get("origin") or "").strip().lower()
    if origin and origin != expected_origin:
        return False
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        parsed = urlsplit(referer)
        if parsed.scheme and parsed.netloc and _normalize_origin(parsed.scheme, parsed.netloc) != expected_origin:
            return False
    # 2. Sessions created by POST /admin/login carry a token that MUST match.
    expected = str(record.get("csrf") or "")
    header_tok = (request.headers.get("x-csrf-token") or "").strip()
    form_tok = ""
    content_type = (request.headers.get("content-type") or "").lower()
    if (
        "application/x-www-form-urlencoded" in content_type
        or "multipart/form-data" in content_type
    ):
        try:
            raw_body = await request.body()
        except Exception:
            raw_body = b""
        form_tok = _extract_csrf_from_raw_body(content_type, raw_body)
    presented = header_tok or form_tok
    if expected:
        # Real session: a missing token is a CSRF attempt, not a legacy client.
        return bool(presented) and _safe_compare(presented, expected)
    # 3. Legacy record without a token: only accept when no token was sent at all.
    return not presented


_CSRF_FORM_RE = re.compile(
    r"(<form\b[^>]*\bmethod\s*=\s*['\"]?post['\"]?[^>]*>)",
    re.IGNORECASE,
)


def _inject_csrf_inputs(html_body: str, csrf_token: str) -> str:
    if not csrf_token or not html_body:
        return html_body
    hidden = f'<input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}">'

    def _repl(match):
        tag = match.group(1)
        return tag + hidden

    return _CSRF_FORM_RE.sub(_repl, html_body)


def _render_error_page(status_code: int, title: str, detail: str) -> str:
    """Standalone styled page for 403/404/500 responses; never leaks a traceback."""
    safe_title = html.escape(str(title))
    safe_detail = html.escape(str(detail))
    safe_back = html.escape(tr("web_back_dashboard"))
    code = int(status_code)
    return (
        "<!doctype html><html lang='fa' dir='rtl'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<link rel='icon' type='image/svg+xml' href='{BRAND_LOGO_URI}'>"
        f"<title>{code} · {safe_title}</title>"
        "<style>@font-face{font-family:'Vazirmatn';src:url('/assets/fonts/Vazirmatn-Regular.ttf') format('truetype');font-weight:400;font-display:swap}"
        "@font-face{font-family:'Vazirmatn';src:url('/assets/fonts/Vazirmatn-Bold.ttf') format('truetype');font-weight:700;font-display:swap}"
        ":root{color-scheme:light dark;--bg:#f4f7fb;--card:#ffffff;--line:rgba(15,23,42,.12);--text:#0f172a;--muted:#64748b;--accent:#2596ff;--accent-ink:#ffffff}"
        "@media(prefers-color-scheme:dark){:root{--bg:#07131f;--card:rgba(16,34,54,.72);--line:rgba(255,255,255,.16);--text:#eef6ff;--muted:#9cb8cf;--accent:#38e8ff;--accent-ink:#061420}}"
        "*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;"
        "font-family:'Vazirmatn',Tahoma,sans-serif;background:radial-gradient(900px 500px at 15% 0%,rgba(56,232,255,.16),transparent 55%),var(--bg);color:var(--text)}"
        ".box{max-width:460px;width:100%;background:var(--card);border:1px solid var(--line);"
        "border-radius:20px;padding:28px;backdrop-filter:blur(18px);text-align:center;box-shadow:0 20px 60px -24px rgba(0,0,0,.35)}"
        "h1{margin:0 0 8px;font-size:48px;color:var(--accent)}h2{margin:0 0 10px;font-size:18px}p{margin:0 0 20px;color:var(--muted);font-size:14px;line-height:1.9}"
        "a{display:inline-block;padding:10px 20px;border-radius:10px;background:var(--accent);"
        "color:var(--accent-ink);text-decoration:none;font-weight:700}</style></head>"
        f"<body><div class='box'><h1>{code}</h1><h2>{safe_title}</h2><p>{safe_detail}</p>"
        f"<a href='/admin'>{safe_back}</a></div></body></html>"
    )


@app.exception_handler(StarletteHTTPException)
async def web_http_exception_handler(request: Request, exc: StarletteHTTPException):
    path = request.url.path or ""
    if path.startswith("/admin") or path == "/":
        if exc.status_code == 404:
            return HTMLResponse(
                _render_error_page(404, tr("web_err_404_title"), tr("web_err_404_body")),
                status_code=404,
            )
        detail = exc.detail if isinstance(exc.detail, str) and exc.detail else tr("web_err_500_body")
        title = tr("web_err_404_title") if exc.status_code == 404 else f"خطای {exc.status_code}"
        return HTMLResponse(_render_error_page(exc.status_code, title, detail), status_code=exc.status_code)
    return HTMLResponse(str(exc.detail), status_code=exc.status_code)


@app.exception_handler(Exception)
async def web_unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled web error on %s %s: %s", request.method, request.url.path, exc)
    return HTMLResponse(
        _render_error_page(500, tr("web_err_500_title"), tr("web_err_500_body")),
        status_code=500,
    )


def _login_blocked(client_ip: str) -> bool:
    now = time.time()
    attempts = [t for t in _LOGIN_ATTEMPTS.get(client_ip, []) if now - t < LOGIN_LOCKOUT_SECONDS]
    _LOGIN_ATTEMPTS[client_ip] = attempts
    return len(attempts) >= LOGIN_MAX_ATTEMPTS


def _record_failed_login(client_ip: str) -> None:
    _LOGIN_ATTEMPTS.setdefault(client_ip, []).append(time.time())


def _client_ip(request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    return (forwarded.split(",")[0].strip() if forwarded else None) or (request.client.host if request.client else "unknown")
WEB_SESSION_TTL = 60 * 60 * 8

# Every admin-panel template renders through this environment: jinja2.Template
# does not autoescape, and panel/category/product names and Telegram names are
# attacker-controlled (a Telegram user's first_name is stored on /start).
_JINJA = Environment(autoescape=True)

_ALLOWED_FONT_FILES = {
    "Vazirmatn-Regular.ttf": "font/ttf",
    "Vazirmatn-Bold.ttf": "font/ttf",
}


@app.get("/assets/fonts/{filename}")
async def web_font_asset(filename: str):
    media_type = _ALLOWED_FONT_FILES.get(filename)
    if not media_type:
        return HTMLResponse(_render_error_page(404, tr("web_err_404_title"), tr("web_err_404_body")), status_code=404)
    font_path = BASE_DIR / "fonts" / filename
    if not font_path.is_file():
        return HTMLResponse(_render_error_page(404, tr("web_err_404_title"), tr("web_err_404_body")), status_code=404)
    return FileResponse(
        path=str(font_path),
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


WEB_ADMIN_CSS = r"""@font-face{font-family:'Vazirmatn';src:url('/assets/fonts/Vazirmatn-Regular.ttf') format('truetype');font-weight:400;font-style:normal;font-display:swap}
@font-face{font-family:'Vazirmatn';src:url('/assets/fonts/Vazirmatn-Bold.ttf') format('truetype');font-weight:700;font-style:normal;font-display:swap}
:root{--bg:#eef3f8;--bg-grad:radial-gradient(900px 520px at 8% -6%,rgba(37,150,255,.14),transparent 55%),radial-gradient(800px 480px at 96% 4%,rgba(61,219,192,.14),transparent 52%),var(--bg);--surface:rgba(255,255,255,.78);--surface-solid:#ffffff;--line:rgba(15,23,42,.10);--line-2:rgba(15,23,42,.18);--text:#0f172a;--muted:#475569;--muted-2:#64748b;--accent:#0284c7;--accent-2:#0d9488;--accent-soft:rgba(2,132,199,.12);--ok:#059669;--ok-soft:rgba(5,150,105,.12);--danger:#dc2626;--danger-soft:rgba(220,38,38,.11);--warn:#d97706;--radius:16px;--shadow:0 12px 34px -18px rgba(15,23,42,.22);--font:'Vazirmatn',Tahoma,'Segoe UI',sans-serif}
*{box-sizing:border-box}html{color-scheme:light}body{margin:0;min-height:100vh;font-family:var(--font);color:var(--text);background:var(--bg-grad);background-attachment:fixed;font-size:14px;line-height:1.75;-webkit-font-smoothing:antialiased;overflow-x:hidden}
::selection{background:var(--accent);color:#fff}a{color:var(--accent);text-decoration:none}button{font-family:inherit;color:var(--text);background:none}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.shell{display:flex;min-height:100vh}
.side{width:248px;flex-shrink:0;padding:20px 14px;position:sticky;top:0;height:100vh;border-left:1px solid var(--line);background:var(--surface);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);display:flex;flex-direction:column;z-index:20;overflow-y:auto}
.brand{display:flex;align-items:center;gap:11px;padding:6px 10px 18px;font-size:17px;font-weight:700}
.brand .mark{width:34px;height:34px;border-radius:10px;display:block;box-shadow:0 6px 16px rgba(56,232,255,.25)}
.brand span{color:var(--muted);font-weight:400;font-size:12px;display:block}
.nav-label{color:var(--muted-2);font-size:11px;font-weight:700;margin:8px 12px 6px;letter-spacing:.02em}
nav.main-nav{display:flex;flex-direction:column;gap:3px}
nav.main-nav a{display:flex;align-items:center;gap:11px;padding:9px 12px;border-radius:11px;color:var(--muted);font-size:13.5px;font-weight:500;transition:background .16s,color .16s,transform .16s}
nav.main-nav a .ic{width:19px;text-align:center;font-size:14px;opacity:.88}
nav.main-nav a:hover{background:var(--accent-soft);color:var(--text)}
nav.main-nav a.active{background:linear-gradient(135deg,rgba(56,232,255,.20),rgba(37,150,255,.16));color:var(--accent);font-weight:700;border:1px solid var(--line)}
nav.main-nav a.logout{color:var(--danger);margin-top:10px}nav.main-nav a.logout:hover{background:var(--danger-soft)}
.theme-switch{display:inline-flex;border:1px solid var(--line-2);border-radius:99px;padding:2px;gap:2px;text-decoration:none;background:var(--surface)}
.theme-option{padding:5px 11px;border-radius:99px;font-size:11.5px;color:var(--muted);font-weight:600}
body.dark .theme-option[data-theme-option="dark"],body:not(.dark) .theme-option[data-theme-option="light"]{background:linear-gradient(135deg,var(--accent),var(--accent-2));color:#04131d}
nav.main-nav .logout-form{margin-top:10px}nav.main-nav button.logout{display:flex;align-items:center;gap:11px;width:100%;padding:9px 12px;border-radius:11px;background:none;border:0;color:var(--danger);font-size:13.5px;font-weight:600;cursor:pointer;font-family:inherit}nav.main-nav button.logout:hover{background:var(--danger-soft)}
.side-foot{margin-top:auto;padding:12px 10px 2px;font-size:11px;color:var(--muted-2)}
.mobile-bar{display:none}
.main{flex:1;min-width:0;padding:26px 30px 54px;max-width:1320px}
.top{display:flex;justify-content:space-between;align-items:center;gap:14px;margin-bottom:22px;flex-wrap:wrap}
.top h1{margin:0;font-size:21px;font-weight:700}.top .crumb{font-size:12px;color:var(--muted-2);margin-top:2px}
.user-chip{display:flex;align-items:center;gap:8px;padding:6px 12px;border-radius:99px;background:var(--surface);backdrop-filter:blur(16px);border:1px solid var(--line);font-size:12px;color:var(--muted)}
.user-chip .dot{width:8px;height:8px;border-radius:50%;background:var(--ok);box-shadow:0 0 8px var(--ok)}
.user-chip .avatar{width:25px;height:25px;border-radius:50%;background:var(--text);display:grid;place-items:center;font-size:11px;color:var(--surface-solid);font-weight:700}
.flash{display:flex;align-items:center;gap:9px;background:var(--ok-soft);border:1px solid rgba(5,150,105,.35);color:var(--ok);padding:11px 15px;border-radius:var(--radius);margin-bottom:16px;font-size:13px;backdrop-filter:blur(12px)}
.flash:before{content:"✓";font-weight:700}.flash.err{background:var(--danger-soft);border-color:rgba(220,38,38,.35);color:var(--danger)}.flash.err:before{content:"!"}
.card{background:var(--surface);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border:1px solid var(--line);border-radius:var(--radius);padding:20px 22px 22px;margin-bottom:18px;box-shadow:var(--shadow)}
@supports not ((backdrop-filter:blur(1px)) or (-webkit-backdrop-filter:blur(1px))){.card,.side,.stat,.user-chip{background:var(--surface-solid)}}
.card h2{margin:0 0 6px;font-size:15.5px;font-weight:700}.card .muted{margin:0 0 14px}.muted{color:var(--muted);font-size:13px}
.section-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:18px}
.stat{background:var(--surface);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);border:1px solid var(--line);border-radius:var(--radius);padding:16px 18px;box-shadow:var(--shadow);transition:transform .16s,border-color .16s}
.stat:hover{transform:translateY(-2px);border-color:var(--line-2)}
.stat .ic{width:32px;height:32px;border-radius:9px;display:grid;place-items:center;background:var(--accent-soft);font-size:14px;margin-bottom:10px}
.stat small{color:var(--muted);font-size:12px}.stat b{display:block;margin-top:4px;font-size:24px;font-weight:700}
.quick{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.quick a{display:flex;align-items:center;gap:10px;padding:13px 15px;border-radius:12px;color:var(--text);background:var(--surface);border:1px solid var(--line);font-size:13px;font-weight:600;transition:border-color .15s,transform .15s}
.quick a:hover{border-color:var(--accent);transform:translateY(-1px)}
.table-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:12px;background:var(--surface);-webkit-overflow-scrolling:touch}
table{width:100%;border-collapse:collapse;min-width:600px}th,td{text-align:right;padding:10px 14px;font-size:13px;border-bottom:1px solid var(--line);vertical-align:middle}
tr:last-child td{border-bottom:0}th{color:var(--muted);font-weight:700;font-size:12px;background:rgba(148,163,184,.08);white-space:nowrap}
tbody tr:hover{background:rgba(148,163,184,.07)}
.badge{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:99px;font-size:11.5px;font-weight:600;background:var(--ok-soft);color:var(--ok);white-space:nowrap}
.badge:before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}.badge.off{background:var(--danger-soft);color:var(--danger)}.badge.info{background:var(--accent-soft);color:var(--accent)}.badge.warn{background:rgba(245,158,11,.16);color:#fbbf24}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid var(--accent);border-radius:10px;padding:8px 14px;min-height:36px;background:linear-gradient(135deg,var(--accent),var(--accent-2));color:#04131d;font-weight:700;font-size:13px;text-decoration:none;cursor:pointer;transition:filter .14s,transform .12s;white-space:nowrap}
.btn:hover{filter:brightness(1.06)}.btn:disabled,.btn[disabled]{opacity:.5;cursor:not-allowed}
.btn.secondary{background:var(--surface);color:var(--text);border-color:var(--line-2)}.btn.secondary:hover{border-color:var(--accent);filter:none}
.btn.danger,.btn.btn-danger{background:var(--danger-soft);color:var(--danger);border-color:rgba(220,38,38,.35)}.btn.danger:hover,.btn.btn-danger:hover{filter:brightness(1.08)}
.btn.ghost{background:transparent;color:var(--muted);border:1px dashed var(--line-2)}.btn.block{width:100%}
.actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.inline-bar{display:flex;gap:14px;flex-wrap:wrap;align-items:center}
.switch-row{display:inline-flex;align-items:center;gap:8px;margin:0;cursor:pointer}
.switch-row input[type=checkbox]{width:auto;margin:0}
form.form-grid{display:grid;gap:14px;max-width:580px}
label{display:block;font-size:12.5px;color:var(--muted);font-weight:600;margin-bottom:6px}.field{display:flex;flex-direction:column}
input,select,textarea{width:100%;background:var(--surface);color:var(--text);border:1px solid var(--line-2);padding:9px 12px;border-radius:10px;font-size:13.5px;font-family:inherit;outline:none;transition:border-color .15s,box-shadow .15s}
input::placeholder{color:var(--muted-2)}input:focus,select:focus,textarea:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}select{cursor:pointer}
select option{background:var(--surface-solid);color:var(--text)}
.hint{font-size:11.5px;color:var(--muted-2);margin-top:5px}.form-actions{display:flex;gap:8px;margin-top:4px;flex-wrap:wrap}
.empty{color:var(--muted);padding:30px 10px;text-align:center;font-size:13px;display:flex;flex-direction:column;align-items:center;gap:6px}.empty .ic{font-size:24px;opacity:.6}
pre{background:rgba(0,0,0,.22);border:1px solid var(--line);padding:14px;border-radius:10px;line-height:1.9;overflow:auto;font-size:12.5px}
code{font-size:12.5px;background:rgba(148,163,184,.14);padding:2px 6px;border-radius:6px;direction:ltr;display:inline-block}
.note{margin-top:12px;color:var(--muted);font-size:12.5px}
.filter-bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
.filter-bar input,.filter-bar select{width:auto;min-width:150px;flex:1}
.pager{display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-top:14px;font-size:13px;color:var(--muted)}
.sort-form{display:inline-flex;gap:4px;align-items:center}.sort-form input{width:62px;padding:5px 8px;min-height:30px}
.layout-list{display:flex;flex-direction:column;gap:10px;margin-bottom:14px}.layout-row{display:flex;align-items:center;gap:8px;min-height:58px;padding:8px;border:1px dashed var(--line-2);border-radius:10px;flex-wrap:wrap}.row-label{width:64px;color:var(--muted);font-size:11px;font-weight:700}
.layout-btn{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 12px;border:1px solid var(--line-2);border-radius:10px;background:var(--surface);cursor:grab;font-size:13px}.layout-btn .handle{color:var(--muted-2)}.layout-btn.dragging{opacity:.5}
.modal-overlay{position:fixed;inset:0;background:rgba(4,10,18,.62);backdrop-filter:blur(6px);display:none;align-items:center;justify-content:center;z-index:100;opacity:0;transition:opacity .15s}
.modal-overlay.show{display:flex;opacity:1}
.modal{width:min(360px,92vw);background:var(--surface-solid);border:1px solid var(--line-2);border-radius:16px;padding:22px;box-shadow:0 20px 50px -20px rgba(0,0,0,.55);transform:translateY(8px);transition:transform .15s}
.modal-overlay.show .modal{transform:none}
.modal .m-ic{width:38px;height:38px;border-radius:10px;display:grid;place-items:center;background:var(--danger-soft);color:var(--danger);font-size:17px;margin-bottom:12px}
.modal h3{margin:0 0 6px;font-size:15px}.modal p{margin:0 0 18px;font-size:13px;color:var(--muted)}
.modal .m-actions{display:flex;gap:8px}.modal .m-actions .btn{flex:1}
.toast-stack{position:fixed;bottom:20px;left:20px;z-index:200;display:flex;flex-direction:column;gap:8px;max-width:340px}
.toast{display:flex;align-items:flex-start;gap:9px;padding:11px 14px;border-radius:12px;background:rgba(11,26,42,.95);border:1px solid var(--line-2);color:#eef6ff;box-shadow:0 14px 34px -12px rgba(0,0,0,.6);font-size:13px;transform:translateX(-110%);opacity:0;transition:transform .22s,opacity .2s}
.toast.show{transform:none;opacity:1}.toast .t-ic{font-weight:700}.toast.success .t-ic{color:#34d399}.toast.error .t-ic{color:#fb7185}
.toast .t-close{margin-right:auto;cursor:pointer;color:#9ca3af;background:none;border:0;font-size:13px}
.err-box{margin-top:12px;background:var(--danger-soft);border:1px solid rgba(220,38,38,.35);color:var(--danger);padding:10px 14px;border-radius:10px;font-size:12.5px}
.toplink{font-size:13px}
.upload-box{margin:0 0 16px;padding:16px;background:rgba(148,163,184,.07);border:1px solid var(--line);border-radius:12px}
.upload-box input[type=file]{width:auto;display:inline-block;margin:8px 0 0;max-width:100%}
.side-scrim{display:none}
/* Dark glassmorphic theme (default) */
body.dark{color-scheme:dark;--bg:#07131f;--bg-grad:radial-gradient(1000px 560px at 6% -8%,rgba(56,232,255,.17),transparent 55%),radial-gradient(880px 520px at 96% 6%,rgba(37,150,255,.18),transparent 52%),radial-gradient(700px 500px at 50% 108%,rgba(61,219,192,.12),transparent 55%),#07131f;--surface:rgba(16,34,54,.62);--surface-solid:#0f2236;--line:rgba(255,255,255,.11);--line-2:rgba(255,255,255,.18);--text:#eef6ff;--muted:#9cb8cf;--muted-2:#6f8da6;--accent:#38e8ff;--accent-2:#2596ff;--accent-soft:rgba(56,232,255,.14);--ok:#22c55e;--ok-soft:rgba(34,197,94,.15);--danger:#fb7185;--danger-soft:rgba(251,113,133,.15);--warn:#fbbf24;--shadow:0 16px 40px -20px rgba(0,0,0,.65)}
body.dark .mobile-bar{background:var(--surface);border-bottom:1px solid var(--line)}
body.dark .table-wrap{background:var(--surface)}
body.dark tbody tr:hover{background:rgba(255,255,255,.045)}
body.dark pre,body.dark code{background:rgba(255,255,255,.07)}
body.dark .modal{box-shadow:0 20px 50px -20px rgba(0,0,0,.75)}
body.dark .avatar{background:var(--line-2);color:var(--text)}
.spark{display:flex;align-items:flex-end;gap:10px;height:110px;padding:6px 0 0}
.spark-col{display:flex;flex-direction:column;align-items:center;gap:6px;flex:1;min-width:0}
.spark-col small{color:var(--muted);font-size:10.5px}
.spark-bar{width:100%;max-width:34px;min-height:4px;background:linear-gradient(180deg,var(--accent),var(--accent-2));border-radius:6px 6px 0 0;opacity:.92}
.pill{display:inline-block;padding:2px 10px;border-radius:99px;background:rgba(148,163,184,.12);border:1px solid var(--line-2);font-size:11.5px;color:var(--muted)}
.pill.ok{background:var(--ok-soft);border-color:rgba(34,197,94,.35);color:var(--ok)}
.pill.bad{background:var(--danger-soft);border-color:rgba(251,113,133,.35);color:var(--danger)}
.login-box{width:min(380px,92vw);background:var(--surface);backdrop-filter:blur(22px);border:1px solid var(--line-2);border-radius:20px;padding:30px 26px;box-shadow:var(--shadow)}
.login-box h2{margin:0 0 6px;font-size:19px}.login-box p{margin:0 0 18px;color:var(--muted);font-size:13px}
.login-box .mark{margin-bottom:16px}
.login-box label{margin-bottom:6px}
.login-box button{width:100%;margin-top:12px;border:0;border-radius:10px;padding:11px;min-height:42px;background:linear-gradient(135deg,var(--accent),var(--accent-2));color:#04131d;font-weight:700;font-size:13.5px;cursor:pointer}
.login-box button:hover{filter:brightness(1.06)}
.login-box button#toggle-login-password{margin-top:8px;background:transparent;color:var(--muted);border:1px solid var(--line-2)}
body.login{display:grid;place-items:center}
@media(max-width:1080px){.grid{grid-template-columns:repeat(2,1fr)}}
@media(max-width:900px){.main{padding:22px}}
@media(max-width:720px){.shell{flex-direction:column}.side{position:fixed;right:0;top:0;width:264px;height:100vh;transform:translateX(100%);transition:transform .22s;border-left:1px solid var(--line)}.side.open{transform:none}.side-scrim{display:block;position:fixed;inset:0;background:rgba(4,10,18,.55);z-index:15;opacity:0;pointer-events:none;transition:opacity .2s}.side-scrim.show{opacity:1;pointer-events:auto}.mobile-bar{display:flex;align-items:center;justify-content:space-between;padding:12px 16px;position:sticky;top:0;z-index:10;background:var(--surface);backdrop-filter:blur(18px);border-bottom:1px solid var(--line)}.mobile-bar .brand{padding:0;font-size:15px}.mobile-bar .mark{width:28px;height:28px}.burger{width:36px;height:36px;border-radius:10px;border:1px solid var(--line-2);background:var(--surface);cursor:pointer;font-size:16px}.main{padding:18px 14px 44px}.quick{grid-template-columns:1fr}.top h1{font-size:18px}}
@media(max-width:520px){.grid{grid-template-columns:1fr}.form-actions{flex-direction:column}.form-actions .btn{width:100%}}
@media(prefers-reduced-motion:reduce){*{animation-duration:.001ms!important;transition-duration:.001ms!important}}
.btn-success{background:var(--ok);border-color:var(--ok);color:#fff}.btn-success:hover{filter:brightness(1.06)}
.btn-danger{background:var(--danger-soft);border-color:rgba(220,38,38,.35);color:var(--danger)}.btn-danger:hover{filter:brightness(1.06)}
.btn-warn{background:var(--surface);border-color:rgba(245,158,11,.4);color:var(--warn)}.btn-warn:hover{filter:brightness(.97)}
.btn-info{background:var(--accent-soft);border-color:var(--accent);color:var(--accent)}.btn-info:hover{filter:brightness(.97)}
"""

WEB_ADMIN_JS = r"""
(function(){"use strict";
function initDrawer(){var burger=document.querySelector("[data-burger]");var side=document.querySelector(".side");var scrim=document.querySelector(".side-scrim");if(!burger||!side)return;function open(){side.classList.add("open");scrim&&scrim.classList.add("show")}function close(){side.classList.remove("open");scrim&&scrim.classList.remove("show")}burger.addEventListener("click",function(){side.classList.contains("open")?close():open()});scrim&&scrim.addEventListener("click",close);side.querySelectorAll("a").forEach(function(a){a.addEventListener("click",close)})}
var stack;function ensureStack(){if(stack)return stack;stack=document.createElement("div");stack.className="toast-stack";document.body.appendChild(stack);return stack}
function showToast(message,type){if(!message)return;var s=ensureStack();var el=document.createElement("div");el.className="toast "+(type==="error"?"error":"success");var ic=document.createElement("span");ic.className="t-ic";ic.textContent=type==="error"?"!":"✓";var msg=document.createElement("span");msg.textContent=String(message);var cls=document.createElement("button");cls.type="button";cls.className="t-close";cls.setAttribute("aria-label","بستن");cls.textContent="✕";el.appendChild(ic);el.appendChild(msg);el.appendChild(cls);s.appendChild(el);requestAnimationFrame(function(){el.classList.add("show")});function remove(){el.classList.remove("show");setTimeout(function(){el.remove()},250)}cls.addEventListener("click",remove);setTimeout(remove,4200)}
window.LiteToast=showToast;
function initFlashAsToast(){var flash=document.querySelector(".flash");if(flash)showToast(flash.textContent.trim(),flash.classList.contains("err")?"error":"success")}
function ensureModal(){var existing=document.getElementById("confirm-modal");if(existing)return existing;var overlay=document.createElement("div");overlay.className="modal-overlay";overlay.id="confirm-modal";overlay.innerHTML='<div class="modal"><div class="m-ic">!</div><h3 id="confirm-title">حذف این مورد؟</h3><p id="confirm-body">این عملیات قابل بازگشت نیست.</p><div class="m-actions"><button type="button" class="btn secondary" data-cancel>انصراف</button><button type="button" class="btn danger" data-confirm>حذف کن</button></div></div>';document.body.appendChild(overlay);return overlay}
function initDeleteModals(){var forms=document.querySelectorAll("form[data-confirm-delete]");if(!forms.length)return;var overlay=ensureModal();var titleEl=overlay.querySelector("#confirm-title");var bodyEl=overlay.querySelector("#confirm-body");var cancelBtn=overlay.querySelector("[data-cancel]");var confirmBtn=overlay.querySelector("[data-confirm]");var pendingForm=null;function close(){overlay.classList.remove("show");pendingForm=null}forms.forEach(function(form){form.addEventListener("submit",function(e){if(form.dataset.confirmed==="1")return;e.preventDefault();pendingForm=form;titleEl.textContent=form.getAttribute("data-confirm-title")||"حذف این مورد؟";bodyEl.textContent=form.getAttribute("data-confirm-delete")||"این عملیات قابل بازگشت نیست.";overlay.classList.add("show")})});cancelBtn.addEventListener("click",close);overlay.addEventListener("click",function(e){if(e.target===overlay)close()});document.addEventListener("keydown",function(e){if(e.key==="Escape")close()});confirmBtn.addEventListener("click",function(){if(!pendingForm)return;pendingForm.dataset.confirmed="1";pendingForm.requestSubmit?pendingForm.requestSubmit():pendingForm.submit();close()})}
function initCsrfFetch(){var meta=document.querySelector('meta[name="csrf-token"]');var tok=meta?meta.getAttribute("content"):"";if(!tok||!window.fetch)return;var origFetch=window.fetch.bind(window);window.fetch=function(input,init){init=init||{};var method=String(init.method||(input&&input.method)||"GET").toUpperCase();if(method!=="GET"&&method!=="HEAD"&&method!=="OPTIONS"){var url=typeof input==="string"?input:(input&&input.url)||"";var sameOrigin=true;if(url&&/^https?:\/\//i.test(url)){try{sameOrigin=new URL(url,window.location.href).origin===window.location.origin}catch(e){sameOrigin=false}}if(sameOrigin){var headers=new Headers(init.headers||(input&&input.headers)||undefined);if(!headers.has("X-CSRF-Token"))headers.set("X-CSRF-Token",tok);init.headers=headers}}}return origFetch(input,init)}}
function initDoubleSubmitGuard(){document.querySelectorAll("form").forEach(function(form){if(form.dataset.noGuard==="1"||form.hasAttribute("data-confirm-delete"))return;form.addEventListener("submit",function(e){if(form.dataset.submitting==="1"){e.preventDefault();return}form.dataset.submitting="1";var btns=form.querySelectorAll("button[type=submit],button:not([type])");setTimeout(function(){btns.forEach(function(b){b.disabled=true;b.dataset.origText=b.textContent;if(b.textContent.trim().length<28)b.textContent="در حال پردازش..."})},0)})});window.addEventListener("pageshow",function(){document.querySelectorAll("form[data-submitting='1']").forEach(function(form){delete form.dataset.submitting;form.querySelectorAll("button[disabled]").forEach(function(b){b.disabled=false;if(b.dataset.origText)b.textContent=b.dataset.origText})})})}
function initHomeLayoutDrag(){var box=document.getElementById("layout");if(!box)return;var dragEl=null;box.querySelectorAll(".layout-row").forEach(function(row){row.addEventListener("dragover",function(e){e.preventDefault();if(e.dataTransfer)e.dataTransfer.dropEffect="move"});row.addEventListener("drop",function(e){e.preventDefault();var target=e.target.closest(".layout-btn");if(!dragEl||target===dragEl)return;if(target&&target.parentNode===row){var rect=target.getBoundingClientRect();row.insertBefore(dragEl,(e.clientY-rect.top)>rect.height/2?target.nextSibling:target)}else{row.appendChild(dragEl)}})});box.querySelectorAll(".layout-btn").forEach(function(btn){btn.addEventListener("dragstart",function(e){dragEl=btn;if(e.dataTransfer){e.dataTransfer.effectAllowed="move";e.dataTransfer.setData("text/plain",btn.dataset.key||"")}btn.classList.add("dragging")});btn.addEventListener("dragend",function(){btn.classList.remove("dragging");dragEl=null})})}
function initPasswordToggles(){document.querySelectorAll("input[type=password]").forEach(function(input){var button=document.createElement("button");button.type="button";button.className="btn secondary";button.style.marginTop="8px";button.textContent="نمایش رمز";button.addEventListener("click",function(){var visible=input.type==="text";input.type=visible?"password":"text";button.textContent=visible?"نمایش رمز":"مخفی‌کردن رمز"});input.parentNode.appendChild(button)})}
document.addEventListener("DOMContentLoaded",function(){initCsrfFetch();initDrawer();initFlashAsToast();initDeleteModals();initDoubleSubmitGuard();initHomeLayoutDrag();initPasswordToggles()});
})();
"""

BRAND_LOGO_URI = "data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCIgcm9sZT0iaW1nIiBhcmlhLWxhYmVsPSJMaXRlIEJvdCI+CiAgPGRlZnM+CiAgICA8bGluZWFyR3JhZGllbnQgaWQ9ImciIHgxPSIwIiB5MT0iMCIgeDI9IjEiIHkyPSIxIj4KICAgICAgPHN0b3Agb2Zmc2V0PSIwIiBzdG9wLWNvbG9yPSIjN2M5ZWZmIi8+CiAgICAgIDxzdG9wIG9mZnNldD0iMSIgc3RvcC1jb2xvcj0iIzNkZGJjMCIvPgogICAgPC9saW5lYXJHcmFkaWVudD4KICAgIDxjbGlwUGF0aCBpZD0iYyI+PGNpcmNsZSBjeD0iMzIiIGN5PSIzMiIgcj0iMjMiLz48L2NsaXBQYXRoPgogIDwvZGVmcz4KICA8cmVjdCB4PSIyIiB5PSIyIiB3aWR0aD0iNjAiIGhlaWdodD0iNjAiIHJ4PSIxNiIgZmlsbD0idXJsKCNnKSIvPgogIDxjaXJjbGUgY3g9IjMyIiBjeT0iMzIiIHI9IjIzIiBmaWxsPSJub25lIiBzdHJva2U9IiMwYjEwMjAiIHN0cm9rZS13aWR0aD0iNC41IiBvcGFjaXR5PSIuOTIiLz4KICA8ZyBjbGlwLXBhdGg9InVybCgjYykiIHN0cm9rZT0iIzBiMTAyMCIgc3Ryb2tlLXdpZHRoPSI0LjUiIG9wYWNpdHk9Ii45MiIgZmlsbD0ibm9uZSI+CiAgICA8cGF0aCBkPSJNOSAzMmg0Nk0zMiA5djQ2TTE0LjUgMTguNWM5LjUgOCAyNS41IDggMzUgME0xNC41IDQ1LjVjOS41LTggMjUuNS04IDM1IDAiLz4KICA8L2c+CiAgPGVsbGlwc2UgY3g9IjMyIiBjeT0iMzIiIHJ4PSIxMCIgcnk9IjIzIiBmaWxsPSJub25lIiBzdHJva2U9IiMwYjEwMjAiIHN0cm9rZS13aWR0aD0iNC41IiBvcGFjaXR5PSIuOTIiLz4KICA8cGF0aCBkPSJNMjIuNSAzMmw2LjUgNi41TDQyIDI1LjUiIGZpbGw9Im5vbmUiIHN0cm9rZT0iI2ZmZmZmZiIgc3Ryb2tlLXdpZHRoPSI1IiBzdHJva2UtbGluZWNhcD0icm91bmQiIHN0cm9rZS1saW5lam9pbj0icm91bmQiLz4KPC9zdmc+"


WEB_ADMIN_HTML = ("""
<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="csrf-token" content="{{ csrf_token }}">
<link rel="icon" type="image/svg+xml" href="{{ logo }}"><title>{{ title }} · {{ brand }}</title>
<script>(function(){try{var t=localStorage.getItem('lite_theme');if(t==='light'||t==='dark'){var m=document.cookie.match(/(?:^|; )lite_theme=([^;]+)/);var c=m?decodeURIComponent(m[1]):'dark';if(t!==c){document.cookie='lite_theme='+encodeURIComponent(t)+'; path=/; max-age=31536000; SameSite=Strict';document.documentElement.className='theme-sync-'+t;location.reload();}}}catch(e){}})();</script>
<style>__CSS__</style></head><body class="{{ body_class }}">
<div class="mobile-bar"><div class="brand"><img class="mark" src="{{ logo }}" alt="" width="30" height="30"> {{ brand }}</div><button class="burger" data-burger aria-label="منو">☰</button></div>
<div class="side-scrim"></div>
<div class="shell">
<aside class="side"><div class="brand"><img class="mark" src="{{ logo }}" alt="" width="30" height="30"><div>{{ brand }} <span>پنل مدیریت</span></div></div>
<div class="nav-label">مدیریت سامانه</div>
<nav class="main-nav">{% for key,label,icon in nav %}<a href="/admin?section={{key}}" class="{% if section==key %}active{% endif %}"><span class="ic">{{icon}}</span>{{label}}</a>{% endfor %}<form method="post" action="/admin/logout" class="logout-form"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><button type="submit" class="logout"><span class="ic">⏻</span>خروج</button></form></nav>
<div class="side-foot">{{ brand }}</div>
</aside>
<main class="main"><div class="top"><div><h1>{{ title }}</h1><div class="crumb">مدیریت / {{ title }}</div></div><div class="user-chip"><a class="theme-switch" href="/admin/toggle-theme?section=/admin?section={{ section }}"><span class="theme-option" data-theme-option="light">☀️ روشن</span><span class="theme-option" data-theme-option="dark">🌙 تیره</span></a><div class="avatar">A</div><span class="dot"></span> پنل مدیریت</div></div>
{% if storage_warning %}<div class="flash volume-warning" style="border:1px solid #c0392b;background:#fdecea;color:#7b241c;font-weight:700;line-height:1.9">{{storage_warning}}</div>{% endif %}
{% if flash %}<div class="flash">{{flash}}</div>{% endif %}
{{ body|safe }}
</main></div>
<script>__JS__</script>
</body></html>
""").replace("__CSS__", WEB_ADMIN_CSS).replace("__JS__", WEB_ADMIN_JS)

WEB_NAV = [
    ("dashboard", "نمای کلی", "🏠"),
    ("orders", "سفارش‌ها", "🧾"),
    ("runtime", "تنظیمات", "⚙️"),
    ("channels", "عضویت اجباری", "📢"),
    ("discounts", "کد تخفیف", "🏷"),
    ("usage_card", "کارت مصرف", "🖼"),
    ("gateways", "درگاه پرداخت", "💳"),
    ("backups", "بک‌آپ", "💾"),
    ("panels", "پنل‌ها", "🌐"),
    ("products", "محصولات", "🛍"),
    ("home", "دکمه‌های ربات", "🧩"),
    ("users", "کاربران", "👥"),
]

def sales_last_days(days: int = 7) -> list[dict]:
    """Approved revenue per day for the mini chart (Persian weekday labels)."""
    connection = get_db()
    try:
        rows = connection.execute(
            "SELECT date(created_at) AS d, SUM(amount) AS total, COUNT(*) AS cnt "
            "FROM orders WHERE status='approved' AND created_at >= date('now', ?) GROUP BY d",
            (f"-{days - 1} days",),
        ).fetchall()
    finally:
        connection.close()
    by_date = {row["d"]: (row["total"] or 0, row["cnt"]) for row in rows}
    result = []
    fa_week = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه"]
    for offset in range(days - 1, -1, -1):
        import datetime as _dt
        day = _dt.date.today() - _dt.timedelta(days=offset)
        total, cnt = by_date.get(day.isoformat(), (0, 0))
        result.append({"date": day.isoformat(), "label": fa_week[day.weekday()], "total": total, "count": cnt})
    return result


_PANEL_STATUS_CACHE: tuple[float, str, tuple, list[dict]] | None = None


def panel_server_status(timeout: float = 2.5) -> list[dict]:
    """One liveness probe per active panel; results are honest and cached briefly."""
    global _PANEL_STATUS_CACHE
    if hasattr(panel_server_status, "_cache") and panel_server_status._cache is None:
        _PANEL_STATUS_CACHE = None
    connection = get_db()
    try:
        rows = connection.execute(
            "select name, base_url, active, panel_type from xui_panels order by id"
        ).fetchall()
    finally:
        connection.close()
    panels = [
        {
            "name": row["name"],
            "base_url": row["base_url"],
            "active": row["active"],
            "panel_type": row["panel_type"] or "xui",
        }
        for row in rows
    ]
    cache_sig = (str(DATABASE_FILE), tuple((p["name"], p["base_url"], p["active"], p["panel_type"]) for p in panels))
    cached = _PANEL_STATUS_CACHE
    if cached and cached[1] == cache_sig[0] and cached[2] == cache_sig[1] and time.time() - cached[0] < 60:
        return cached[3]
    results = []
    for panel in panels:
        if not panel["active"]:
            results.append({"name": panel["name"], "type": panel["panel_type"], "alive": None})
            continue
        try:
            response = httpx.get(panel["base_url"].rstrip("/") + "/", timeout=timeout, follow_redirects=False)
            alive = response.status_code < 500
        except Exception:
            alive = False
        results.append({"name": panel["name"], "type": panel["panel_type"], "alive": alive})
    _PANEL_STATUS_CACHE = (time.time(), cache_sig[0], cache_sig[1], results)
    return results


async def panel_server_status_async(timeout: float = 2.5) -> list[dict]:
    """Non-blocking concurrent liveness probe for active panels (safe on event loop)."""
    global _PANEL_STATUS_CACHE
    if hasattr(panel_server_status, "_cache") and panel_server_status._cache is None:
        _PANEL_STATUS_CACHE = None
    connection = get_db()
    try:
        rows = connection.execute(
            "select name, base_url, active, panel_type from xui_panels order by id"
        ).fetchall()
    finally:
        connection.close()
    panels = [
        {
            "name": row["name"],
            "base_url": row["base_url"],
            "active": row["active"],
            "panel_type": row["panel_type"] or "xui",
        }
        for row in rows
    ]
    cache_sig = (str(DATABASE_FILE), tuple((p["name"], p["base_url"], p["active"], p["panel_type"]) for p in panels))
    cached = _PANEL_STATUS_CACHE
    if cached and cached[1] == cache_sig[0] and cached[2] == cache_sig[1] and time.time() - cached[0] < 60:
        return cached[3]
    active_indices = [idx for idx, p in enumerate(panels) if p["active"]]
    results: list[dict] = [
        {"name": p["name"], "type": p["panel_type"], "alive": (None if not p["active"] else False)}
        for p in panels
    ]
    if active_indices:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            async def _probe(url: str):
                resp = await client.get(url)
                return resp.status_code < 500

            probes = await asyncio.gather(
                *(_probe(panels[i]["base_url"].rstrip("/") + "/") for i in active_indices),
                return_exceptions=True,
            )
        for idx, probe_res in zip(active_indices, probes):
            results[idx]["alive"] = bool(probe_res) if isinstance(probe_res, bool) else False
    _PANEL_STATUS_CACHE = (time.time(), cache_sig[0], cache_sig[1], results)
    return results


def _paginate_items(items: list, page_raw, per_page: int = 25) -> tuple[list, int, int, int]:
    total = len(items)
    total_pages = max(1, (total + per_page - 1) // per_page)
    try:
        page = int(str(page_raw or "1").strip())
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    return items[start : start + per_page], page, total_pages, total


def _render_pager_html(base_path: str, page: int, total_pages: int, total_items: int, params: dict[str, str]) -> str:
    if total_pages <= 1:
        return f"<div class='pager'><span>مجموع: <b>{fa_number(total_items)}</b> مورد</span></div>"
    clean_params = {k: v for k, v in params.items() if v}

    def _url(target_page: int) -> str:
        q = {**clean_params, "page": str(target_page)}
        return base_path + "?" + "&".join(f"{k}={quote(str(v))}" for k, v in q.items())

    parts = [f"<span>صفحه <b>{fa_number(page)}</b> از <b>{fa_number(total_pages)}</b> (مجموع {fa_number(total_items)})</span>", "<div class='actions'>"]
    if page > 1:
        parts.append(f"<a class='btn secondary' href='{html.escape(_url(page - 1), quote=True)}'>← قبلی</a>")
    if page < total_pages:
        parts.append(f"<a class='btn secondary' href='{html.escape(_url(page + 1), quote=True)}'>بعدی →</a>")
    parts.append("</div>")
    return "<div class='pager'>" + "".join(parts) + "</div>"


def web_render(section, title, body, request, flash=None):
    theme = request.cookies.get("lite_theme", "light")
    body_class = "dark" if theme == "dark" else ""
    csrf_token = _get_csrf_token(request)
    rendered_body = _inject_csrf_inputs(body, csrf_token)
    return HTMLResponse(_JINJA.from_string(WEB_ADMIN_HTML).render(nav=WEB_NAV, section=section, title=title, body=rendered_body, body_class=body_class, storage_warning=persistent_storage_warning(), flash=flash or request.query_params.get("flash") or request.cookies.get("lite_flash"), brand=brand_name(), logo=BRAND_LOGO_URI, csrf_token=csrf_token))

def web_guard(request):
    token=request.cookies.get(WEB_SESSION_COOKIE)
    record=WEB_SESSIONS.get(token)
    if not record or record["expires"] < time.time():
        if token: WEB_SESSIONS.pop(token, None)
        return False
    return True

def web_login_page(error=""):
    return HTMLResponse(("""<!doctype html><html lang='fa' dir='rtl'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><link rel='icon' type='image/svg+xml' href='__LOGO__'><title>ورود | __BRAND__</title>
<style>
@font-face{font-family:'Vazirmatn';src:url('/assets/fonts/Vazirmatn-Regular.ttf') format('truetype');font-weight:400;font-style:normal;font-display:swap}
@font-face{font-family:'Vazirmatn';src:url('/assets/fonts/Vazirmatn-Bold.ttf') format('truetype');font-weight:700;font-style:normal;font-display:swap}
:root{--bg:#07131f;--glass:rgba(16,34,54,.62);--glass-border-2:rgba(255,255,255,.16);--text:#eef6ff;--muted:#9cb8cf;--accent:#38e8ff;--accent-2:#2596ff;--accent-ink:#061420;--danger:#fb7185;--radius-lg:20px;--radius-sm:10px}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;font-family:'Vazirmatn',Tahoma,sans-serif;color:var(--text);background:radial-gradient(1000px 560px at 6% -8%,rgba(56,232,255,.18),transparent 55%),radial-gradient(880px 520px at 96% 6%,rgba(37,150,255,.18),transparent 52%),radial-gradient(700px 500px at 50% 108%,rgba(61,219,192,.12),transparent 55%),var(--bg);padding:16px}
.login-box{width:min(380px,92vw);background:var(--glass);border:1px solid var(--glass-border-2);border-radius:var(--radius-lg);padding:32px 28px;backdrop-filter:blur(22px);-webkit-backdrop-filter:blur(22px);box-shadow:0 20px 60px -20px rgba(0,0,0,.65)}
.mark{width:46px;height:46px;border-radius:13px;display:block;margin-bottom:18px;box-shadow:0 6px 18px rgba(56,232,255,.28)}
.login-box h2{margin:0 0 6px;font-size:19px}.login-box p{margin:0 0 22px;color:var(--muted);font-size:13px}
label{display:block;font-size:12.5px;color:var(--muted);font-weight:600;margin-bottom:7px}
input{width:100%;background:rgba(255,255,255,.05);color:var(--text);border:1px solid var(--glass-border-2);padding:12px 13px;border-radius:var(--radius-sm);font-size:13.5px;font-family:inherit;outline:none}
input:focus{border-color:var(--accent);background:rgba(56,232,255,.08);box-shadow:0 0 0 3px rgba(56,232,255,.16)}
button{width:100%;margin-top:16px;border:0;border-radius:var(--radius-sm);padding:12px;min-height:44px;background:linear-gradient(135deg,var(--accent),var(--accent-2));color:var(--accent-ink);font-weight:700;font-size:13.5px;cursor:pointer}
button:hover{filter:brightness(1.07)}
.err-box{margin-top:14px;background:rgba(251,113,133,.14);border:1px solid rgba(251,113,133,.35);color:#ffe0e5;padding:11px 14px;border-radius:var(--radius-sm);font-size:12.5px}
</style></head><body>
<form class='login-box' method='post' action='/admin/login'>
<img class='mark' src='__LOGO__' alt='' width='46' height='46'>
<h2>ورود به __BRAND__</h2>
<p>رمز پنل را وارد کنید.</p>
<label>رمز عبور</label>
<input name='password' type='password' required autofocus placeholder='••••••••'>
<button type='button' id='toggle-login-password' style='width:100%;margin-top:10px;background:transparent;color:var(--muted);border:1px solid var(--glass-border-2);border-radius:var(--radius-sm);padding:10px;cursor:pointer'>نمایش رمز</button>
<button>ورود</button>
<script>document.getElementById('toggle-login-password').addEventListener('click',function(){var input=document.querySelector("input[name=password]");var visible=input.type==='text';input.type=visible?'password':'text';this.textContent=visible?'نمایش رمز':'مخفی‌کردن رمز'})</script>
""" + (f"<div class='err-box'>{html.escape(error)}</div>" if error else "") + """
</form></body></html>""").replace("__BRAND__", html.escape(brand_name())).replace("__LOGO__", BRAND_LOGO_URI))

@app.get("/", response_class=HTMLResponse)
async def web_root():
    return RedirectResponse("/admin", status_code=307)

@app.post("/admin/runtime/{service}/{action}")
async def web_runtime_service(service: str, action: str, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    if IS_CONTAINER_PLATFORM:
        message = "این پلتفرم از کنترل سرویس پشتیبانی نمی‌کند؛ سرویس‌ها خودکار مدیریت می‌شوند."
        return RedirectResponse(f"/admin?section=runtime&flash={quote(message)}", status_code=303)
    try:
        command = build_service_command(service, action)
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        ok = result.returncode == 0
    except (ValueError, OSError, subprocess.SubprocessError):
        ok = False
    message = "عملیات با موفقیت انجام شد." if ok else "عملیات انجام نشد؛ وضعیت دسترسی systemd را بررسی کن."
    return RedirectResponse(f"/admin?section=runtime&flash={quote(message)}", status_code=303)


@app.post("/admin/runtime/config")
async def web_runtime_config(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    bot_token = str(form.get("bot_token") or "").strip()
    admin_ids = str(form.get("admin_ids") or "").strip()
    password = str(form.get("web_password") or "")
    password_again = str(form.get("web_password_again") or "")
    has_support_id = "support_id" in form
    has_support_username = "support_username" in form
    has_reseller_text = "reseller_panel_text" in form
    support_id = str(form.get("support_id") or "").strip()
    support_username = str(form.get("support_username") or "").strip().lstrip("@")
    reseller_panel_text_input = str(form.get("reseller_panel_text") or "").strip()
    brand_name_input = re.sub(r"\s+", " ", str(form.get("brand_name") or "")).strip()
    if bot_token and len(bot_token) < 10:
        return RedirectResponse("/admin?section=runtime&flash=" + quote("Bot Token واردشده معتبر نیست."), status_code=303)
    if password or password_again:
        if password != password_again or len(password) < 8:
            return RedirectResponse("/admin?section=runtime&flash=" + quote("رمزها برابر نیستند یا کمتر از ۸ کاراکتر هستند."), status_code=303)
    if support_id and not support_id.isdigit():
        return RedirectResponse("/admin?section=runtime&flash=" + quote("آیدی پشتیبان باید فقط عدد باشد."), status_code=303)
    updates = {}
    reseller_changed = False
    if bot_token:
        updates["BOT_TOKEN"] = bot_token
    if admin_ids:
        updates["ADMIN_IDS"] = admin_ids
    if support_id:
        updates["SUPPORT_ID"] = support_id
    elif has_support_id and os.getenv("SUPPORT_ID", ""):
        updates["SUPPORT_ID"] = ""
    if support_username:
        updates["SUPPORT_USERNAME"] = support_username
    elif has_support_username and os.getenv("SUPPORT_USERNAME", ""):
        updates["SUPPORT_USERNAME"] = ""
    if reseller_panel_text_input:
        set_bot_setting("reseller_panel_text", reseller_panel_text_input)
        reseller_changed = True
    elif has_reseller_text and (get_bot_setting("reseller_panel_text", "") or "").strip():
        set_bot_setting("reseller_panel_text", "")
        reseller_changed = True
    if brand_name_input:
        set_bot_setting(BRAND_SETTING, brand_name_input[:BRAND_MAX_LENGTH].strip())
        clear_vpn_name_cache()
        usage_card_mod.clear_usage_card_cache()
    if password:
        updates["WEB_ADMIN_PASSWORD"] = password
        # Every existing session knew the old password; all of them must die.
        WEB_SESSIONS.clear()
    if not updates and not reseller_changed:
        return RedirectResponse(f"/admin?section=runtime&flash=" + quote("تغییری برای ذخیره وارد نشده است."), status_code=303)
    if updates:
        try:
            validate_config_updates(updates)
            # On Railway the /app tree is read-only, so the .env may not exist
            # yet. Create it empty first; the update then writes cleanly.
            if IS_CONTAINER_PLATFORM and not ENV_FILE.exists():
                try:
                    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
                    ENV_FILE.write_text("# managed by Lite admin panel\n", encoding="utf-8")
                except OSError:
                    pass
            update_env_file(ENV_FILE, updates)
        except (ValueError, OSError):
            if IS_CONTAINER_PLATFORM:
                message = "ذخیره‌سازی روی این پلتفرم ممکن نیست؛ متغیرها را از تنظیمات Railway تغییر بده."
                return RedirectResponse(f"/admin?section=runtime&flash={quote(message)}", status_code=303)
            return RedirectResponse(f"/admin?section=runtime&flash=" + quote("تنظیمات معتبر نیست یا ذخیره‌سازی انجام نشد."), status_code=303)
    if IS_CONTAINER_PLATFORM:
        # On Railway there is no systemd to restart; the values are saved
        # to .env and take effect after the next redeploy.
        message = "تنظیمات ذخیره شد. برای اعمال کامل، سرویس را redeploy کن."
        return RedirectResponse(f"/admin?section=runtime&flash={quote(message)}", status_code=303)
    restarted = []
    failed = False
    for service_key in ("bot", "web"):
        try:
            result = subprocess.run(build_service_command(service_key, "restart"), capture_output=True, timeout=20)
            if result.returncode == 0:
                restarted.append(service_key)
            else:
                failed = True
        except (OSError, subprocess.SubprocessError):  # TimeoutExpired is a SubprocessError
            failed = True
    if failed and not restarted:
        return RedirectResponse("/admin?section=runtime&flash=" + quote("تنظیمات ذخیره شد ولی restart سرویس‌ها ناموفق بود؛ دسترسی sudoers را بررسی کن."), status_code=303)
    if failed:
        return RedirectResponse("/admin?section=runtime&flash=" + quote("تنظیمات ذخیره شد؛ بعضی سرویس‌ها restart شدند ولی همه موفق نبودند."), status_code=303)
    return RedirectResponse("/admin?section=runtime&flash=" + quote("تنظیمات ذخیره شد و سرویس‌ها برای اعمال تغییرات restart شدند."), status_code=303)


def list_backups(limit: int = 50):
    """لیست بک‌آپ‌های موجود را به‌ترتیب جدیدترین برمی‌گرداند."""

    backup_dir = DATABASE_FILE.parent / "backups"
    if not backup_dir.is_dir():
        return []
    try:
        backups = sorted(
            (p for p in backup_dir.glob("bot_backup_*.db") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []
    result = []
    for path in backups[:limit]:
        try:
            result.append((path, path.stat().st_size))
        except OSError:
            continue
    return result


def restore_database_from(backup_path: Path) -> bool:
    """دیتابیس فعلی را با یک بک‌آپ جایگزین می‌کند.

    از کپی امن sqlite استفاده می‌کند: ابتدا یک کپی ایمنی از دیتابیس فعلی گرفته
    می‌شود، سپس محتوای بک‌آپ انتخاب‌شده پس از اعتبارسنجی در دیتابیس اصلی جایگزین
    می‌گردد. در صورت خطا، دیتابیس اصلی دست‌نخورده می‌ماند.
    """

    if not backup_path.is_file():
        return False
    if not DATABASE_FILE.exists():
        return False

    safety_dir = DATABASE_FILE.parent / "backups"
    tmp_path = DATABASE_FILE.with_suffix(".db.restoring")
    try:
        safety_dir.mkdir(exist_ok=True)
        safety_path = safety_dir / f"pre_restore_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"

        # 1) Safety snapshot of the CURRENT live database before touching it.
        live_src = sqlite3.connect(str(DATABASE_FILE))
        safety_dst = sqlite3.connect(str(safety_path))
        try:
            with safety_dst:
                live_src.backup(safety_dst)
        finally:
            safety_dst.close()
            live_src.close()

        # 2) Validate and copy the selected backup into a staging file.
        restore_src = sqlite3.connect(str(backup_path))
        restore_dst = sqlite3.connect(str(tmp_path))
        try:
            integrity = restore_src.execute("PRAGMA integrity_check").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                return False
            with restore_dst:
                restore_src.backup(restore_dst)
        finally:
            restore_dst.close()
            restore_src.close()

        # 3) Atomically replace the live database and clear stale WAL/SHM sidecars.
        tmp_path.replace(DATABASE_FILE)
        for sidecar in (DATABASE_FILE.with_name(DATABASE_FILE.name + "-wal"), DATABASE_FILE.with_name(DATABASE_FILE.name + "-shm")):
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass
        return True
    except (sqlite3.Error, OSError):
        return False
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


@app.get("/admin/backups")
async def web_backups_list(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    backups = [
        {
            "index": index,
            "name": path.name,
            "quoted_name": quote(path.name),
            "size_kb": max(1, int(size / 1024)),
        }
        for index, (path, size) in enumerate(list_backups(), start=1)
    ]
    body = _JINJA.from_string("""
<div class='card'>
  <div class='section-head'>
    <div>
      <h2>💾 مدیریت بک‌آپ‌ها</h2>
      <p class='muted'>بک‌آپ دیتابیس را دانلود، آپلود یا با نسخه قبلی جایگزین کنید.</p>
    </div>
    <a class='btn secondary' href='/admin?section=runtime'>← بازگشت به تنظیمات</a>
  </div>
  <div class='upload-box' style='margin-top:16px;margin-bottom:0'>
    <b>آپلود بک‌آپ از سیستم:</b>
    <div class='muted' style='margin-top:4px'>فایلی که از تلگرام دانلود کرده‌اید (با پسوند .db) را انتخاب کنید تا بازیابی شود.</div>
    <form method='post' action='/admin/backups/upload' enctype='multipart/form-data' class='actions' style='margin-top:12px'>
      <input type='file' name='file' accept='.db' required style='flex:1;min-width:200px'>
      <button class='btn' type='submit'>⬆ آپلود و بازیابی</button>
    </form>
  </div>
</div>
<div class='card'>
  {% if rows %}
  <div class='table-wrap'>
    <table>
      <tr><th>#</th><th>فایل</th><th>حجم</th><th>عملیات</th></tr>
      {% for r in rows %}
      <tr>
        <td>{{ r.index }}</td>
        <td><code>{{ r.name }}</code></td>
        <td>{{ "{:,}".format(r.size_kb) }} KB</td>
        <td nowrap>
          <div class='actions'>
            <a class='btn' href='/admin/backups/download/{{ r.quoted_name }}'>⬇ دانلود</a>
            <form method='post' action='/admin/backups/restore/{{ r.quoted_name }}' style='display:inline' onsubmit="return confirm('دیتابیس با این بک‌آپ جایگزین شود؟');">
              <button class='btn btn-danger' type='submit'>↩ بازیابی</button>
            </form>
          </div>
        </td>
      </tr>
      {% endfor %}
    </table>
  </div>
  {% else %}
  <div class='empty'><div class='ic'>💾</div>هنوز بک‌آپی ساخته نشده است. از ربات دکمه «💾 بک‌آپ دیتابیس» را بزنید یا منتظر بک‌آپ خودکار بمانید.</div>
  {% endif %}
  <p class='note'>بازیابی دیتابیس: ابتدا یک کپی امنیتی از دیتابیس فعلی گرفته می‌شود، سپس بک‌آپ انتخاب‌شده جایگزین می‌شود. برای دیدن نتیجهٔ کامل، پس از بازیابی سرویس را redeploy کنید.</p>
</div>
""").render(rows=backups)
    return web_render("backups", "بک‌آپ‌ها", body, request)


@app.post("/admin/backups/upload")
async def web_backup_upload(request: Request, file: UploadFile):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    if not file.filename.lower().endswith(".db"):
        message = "فقط فایل با پسوند .db قابل آپلود است."
        return RedirectResponse(f"/admin/backups?flash={quote(message)}", status_code=303)
    try:
        contents = await file.read()
        if not contents:
            raise ValueError("empty file")
        backup_dir = DATABASE_FILE.parent / "backups"
        backup_dir.mkdir(exist_ok=True)
        name = file.filename.replace("/", "_").replace("\\", "_")
        if ".." in name:
            raise ValueError("bad name")
        target = backup_dir / f"uploaded_{name}"
        target.write_bytes(contents)
        ok = restore_database_from(target)
        if ok:
            message = (
                "بک‌آپ آپلود و بازیابی شد. برای اعمال کامل روی این پلتفرم، "
                "سرویس را redeploy کن."
                if IS_CONTAINER_PLATFORM
                else "بک‌آپ آپلود و بازیابی شد؛ سرویس‌ها restart شدند."
            )
            if not IS_CONTAINER_PLATFORM:
                for service_key in ("bot", "web"):
                    try:
                        subprocess.run(
                            build_service_command(service_key, "restart"),
                            capture_output=True,
                            timeout=20,
                        )
                    except (OSError, subprocess.SubprocessError):  # TimeoutExpired is a SubprocessError
                        pass
        else:
            message = "فایل آپلود شد ولی معتبر نبود یا بازیابی انجام نشد."
    except (OSError, ValueError):
        message = "آپلود فایل ناموفق بود."
    return RedirectResponse(f"/admin/backups?flash={quote(message)}", status_code=303)


@app.get("/admin/backups/download/{name}")
async def web_backup_download(name: str, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    if "/" in name or "\\" in name or ".." in name:
        return RedirectResponse("/admin/backups", status_code=303)
    backup_path = DATABASE_FILE.parent / "backups" / name
    if not backup_path.is_file():
        return RedirectResponse("/admin/backups", status_code=303)
    return FileResponse(
        path=str(backup_path),
        filename=name,
        media_type="application/octet-stream",
    )


@app.post("/admin/backups/restore/{name}")
async def web_backup_restore(name: str, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    if "/" in name or "\\" in name or ".." in name:
        return RedirectResponse("/admin/backups", status_code=303)
    backup_path = DATABASE_FILE.parent / "backups" / name
    ok = restore_database_from(backup_path)
    if ok:
        message = (
            "بک‌آپ بازیابی شد. برای اعمال کامل روی این پلتفرم، "
            "سرویس را redeploy کن."
            if IS_CONTAINER_PLATFORM
            else "بک‌آپ بازیابی شد؛ سرویس‌ها restart شدند."
        )
        if not IS_CONTAINER_PLATFORM:
            for service_key in ("bot", "web"):
                try:
                    subprocess.run(
                        build_service_command(service_key, "restart"),
                        capture_output=True,
                        timeout=20,
                    )
                except (OSError, subprocess.SubprocessError):  # TimeoutExpired is a SubprocessError
                    pass
    else:
        message = "بازیابی انجام نشد. فایل بک‌آپ معتبر نیست یا دیتابیس در دسترس نیست."
    return RedirectResponse(f"/admin/backups?flash={quote(message)}", status_code=303)


@app.post("/admin/runtime/delete-bot")
async def web_runtime_delete_bot(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    if IS_CONTAINER_PLATFORM:
        message = "این پلتفرم از حذف سرویس پشتیبانی نمی‌کند."
        return RedirectResponse(f"/admin?section=runtime&flash={quote(message)}", status_code=303)
    try:
        subprocess.run(["sudo", "-n", "/usr/local/sbin/litebot-admin", "bot", "remove"], capture_output=True, timeout=20, check=False)
        message = "سرویس Bot حذف شد؛ Web Panel و دیتابیس دست‌نخورده باقی ماندند."
    except (OSError, subprocess.SubprocessError):
        message = "حذف سرویس Bot انجام نشد."
    return RedirectResponse("/admin?section=runtime&flash=" + quote(message), status_code=303)


@app.get("/assets/fonts/{filename}")
async def web_asset_font(filename: str):
    allowed = {
        "Vazirmatn-Regular.ttf": BASE_DIR / "fonts" / "Vazirmatn-Regular.ttf",
        "Vazirmatn-Bold.ttf": BASE_DIR / "fonts" / "Vazirmatn-Bold.ttf",
    }
    font_path = allowed.get(filename)
    if not font_path or not font_path.is_file():
        raise HTTPException(status_code=404, detail="فونت پیدا نشد.")
    return FileResponse(
        path=str(font_path),
        media_type="font/ttf",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def _render_admin_section(section: str, request: Request, connection, sales, sales_max, sales_week_total, servers):
    stats={"users":connection.execute("select count(*) from users").fetchone()[0],"products":connection.execute("select count(*) from products where active=1 and category_id is not null").fetchone()[0],"panels":connection.execute("select count(*) from xui_panels where active=1").fetchone()[0],"orders":connection.execute("select count(*) from orders where status='approved'").fetchone()[0]}
    if section=="backups":
        return RedirectResponse("/admin/backups", status_code=303), ""
    if section=="runtime":
        service_rows = []
        for service_key, service_label in (("bot", "ربات تلگرام"), ("web", "وب‌پنل")):
            if IS_CONTAINER_PLATFORM:
                # On Railway/containers both run in this single process,
                # so both report as healthy when the app itself is up.
                active = True
            else:
                try:
                    result = subprocess.run(["sudo", "-n", "/usr/local/sbin/litebot-admin", service_key, "status"], capture_output=True, text=True, timeout=5)
                    active = result.returncode == 0 and result.stdout.strip() == "active"
                except (OSError, subprocess.SubprocessError):
                    active = False
            service_rows.append({"key": service_key, "label": service_label, "active": active})
        env_values = {}
        if ENV_FILE.exists():
            for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.split("=", 1)
                    env_values[key.strip()] = value.strip().strip("'").strip('"')
        masked_token = "تنظیم شده (مخفی)" if env_values.get("BOT_TOKEN") else "تنظیم نشده"
        masked_password = "تنظیم شده (مخفی)" if env_values.get("WEB_ADMIN_PASSWORD") else "تنظیم نشده"
        masked_ids = "تنظیم شده (مخفی)" if env_values.get("ADMIN_IDS") else "تنظیم نشده"
        body = _JINJA.from_string("""<div class='card'><h2>کنترل سرویس‌ها</h2>{% if container %}<p class='muted'>این پنل روی یک پلتفرم کانتینری اجرا می‌شود و سرویس‌ها را خودِ پلتفرم مدیریت می‌کند؛ دکمه‌های Start/Stop و حذف سرویس اینجا در دسترس نیستند. برای اعمال تغییر توکن یا رمز، در Railway متغیر را عوض کن و Redeploy بزن.</p><div class='table-wrap'><table><tr><th>بخش</th><th>وضعیت</th></tr><tr><td>ربات تلگرام</td><td><span class='badge'>در حال اجرا (همین پروسه)</span></td></tr><tr><td>وب‌پنل</td><td><span class='badge'>در حال اجرا (همین پروسه)</span></td></tr></table></div>{% else %}<p class='muted'>از این بخش می‌توانی Bot و Web Panel را مستقل کنترل کنی.</p><div class='table-wrap'><table><tr><th>سرویس</th><th>وضعیت</th><th>عملیات</th></tr>{% for s in services %}<tr><td>{{s['label']}}</td><td>{% if s['active'] %}<span class='badge'>فعال</span>{% else %}<span class='badge off'>متوقف</span>{% endif %}</td><td><div class='actions'><form method='post' action='/admin/runtime/{{s['key']}}/start'><button class='btn secondary'>Start</button></form><form method='post' action='/admin/runtime/{{s['key']}}/stop'><button class='btn danger'>Stop</button></form><form method='post' action='/admin/runtime/{{s['key']}}/restart'><button class='btn'>Restart</button></form>{% if s['key']=='bot' %}<form method='post' action='/admin/runtime/delete-bot' onsubmit="return confirm('سرویس Bot حذف شود؟ Web Panel و دیتابیس حفظ می‌شوند.')"><button class='btn danger'>حذف Bot</button></form>{% endif %}</div></td></tr>{% endfor %}</table></div>{% endif %}</div><div class='card'><h2>تنظیمات نصب</h2><p class='muted'>مقدارهای حساس نمایش داده نمی‌شوند. رمزها قابل مشاهده نیستند؛ فقط می‌توانی آن‌ها را تغییر بدهی.</p><div class='table-wrap'><table><tr><th>تنظیم</th><th>مقدار امن</th></tr><tr><td>BOT_TOKEN</td><td><code>{{token}}</code></td></tr><tr><td>ADMIN_IDS</td><td><code>{{ids}}</code></td></tr><tr><td>WEB_ADMIN_PASSWORD</td><td>{{password}}</td></tr></table></div><h3>تغییر تنظیمات</h3><form method='post' action='/admin/runtime/config' class='form-grid'><div class='field'><label>Bot Token جدید (خالی = بدون تغییر)</label><input name='bot_token' type='password' data-reveal autocomplete='new-password'></div><div class='field'><label>Admin IDs جدید (مثلاً 123,456؛ خالی = بدون تغییر)</label><input name='admin_ids' inputmode='numeric'></div><div class='field'><label>رمز Web Panel جدید (خالی = بدون تغییر)</label><input name='web_password' type='password' data-reveal autocomplete='new-password' minlength='8'></div><div class='field'><label>تکرار رمز جدید</label><input name='web_password_again' type='password' data-reveal autocomplete='new-password' minlength='8'></div><h2 style='margin-top:18px'>پشتیبانی</h2><p class='muted'>شناسه‌ای که با دکمه‌ی «🆘 پشتیبانی» به کاربران نمایش داده می‌شود. یکی از دو مقدار کافی است؛ username اولویت دارد.</p><div class='field'><label>آیدی عددی تلگرام پشتیبان (SUPPORT_ID)</label><input name='support_id' inputmode='numeric' placeholder='مثلاً 6680008324' value='{{ support_id }}'></div><div class='field'><label>یوزرنیم پشتیبان (SUPPORT_USERNAME، بدون @)</label><input name='support_username' placeholder='مثلاً mahdi_support' value='{{ support_username }}'></div>
<h2 style='margin-top:18px'>🏷 نام برند</h2><p class='muted'>نامی که مشتری در پیام خوش‌آمد، راهنما و عنوان وب‌پنل می‌بیند. نام خودِ ربات به مشتری نشان داده نمی‌شود؛ هر برندی که می‌خواهی اینجا بنویس.</p>
<div class='field'><label>نام برند (خالی = «ربات»)</label><input name='brand_name' maxlength='40' value='{{ brand_value }}' placeholder='مثلاً Hyper VPN'></div>
<h2 style='margin-top:18px'>🏷 پنل نمایندگی</h2><p class='muted'>متن دکمه‌ی «پنل نمایندگی» در ربات؛ لینک پشتیبانی خودکار ته همین متن اضافه می‌شود.</p>
<div class='field'><label>متن پنل نمایندگی (HTML ساده مجاز است)</label><textarea name='reseller_panel_text' rows='5'>{{ reseller_panel_text }}</textarea></div><div class='form-actions'><button class='btn'>ذخیره و اعمال</button></div></form></div>""").render(services=service_rows, container=IS_CONTAINER_PLATFORM, token=masked_token, ids=masked_ids, password=masked_password, support_id=os.getenv("SUPPORT_ID", ""), support_username=os.getenv("SUPPORT_USERNAME", "").lstrip("@"), reseller_panel_text=reseller_panel_text(), brand_value=get_bot_setting(BRAND_SETTING, ""))
        title="کنترل Bot و تنظیمات"
    elif section=="channels":
        channels = membership_mod.list_required_channels(get_db, active_only=False)
        global_enabled = is_membership_globally_enabled(get_bot_setting)
        cache_ttl = get_membership_cache_ttl(
            get_bot_setting,
            os.getenv("REQUIRED_CHANNEL_CACHE_TTL", "45"),
        )
        body = _JINJA.from_string("""
<div class='card'>
  <div class='section-head'>
    <div>
      <h2>📢 عضویت اجباری در کانال‌ها</h2>
      <p class='muted'>می‌توانید چند کانال عمومی (@username) یا خصوصی (chat_id عددی + لینک دعوت) ثبت کنید. هنگام افزودن، ادمین‌بودن ربات در کانال خودکار بررسی می‌شود. ادمین‌ها معاف هستند و در خطای تلگرام سیستم fail-open عمل می‌کند تا کاربران قفل نشوند.</p>
    </div>
    <div>
      {% if global_enabled %}<span class='badge'>سیستم روشن</span>{% else %}<span class='badge off'>سیستم خاموش</span>{% endif %}
    </div>
  </div>
  <form method='post' action='/admin/channels/global' class='inline-bar' style='margin-top:12px'>
    <label class='switch-row'>
      <input type='checkbox' name='enabled' value='1' {% if global_enabled %}checked{% endif %}>
      <span>فعال‌سازی سیستم عضویت اجباری</span>
    </label>
    <div class='field' style='margin:0;max-width:160px'>
      <label>مدت کش (ثانیه، ۱۵ تا ۱۲۰)</label>
      <input name='cache_ttl' type='number' min='15' max='120' value='{{ cache_ttl }}'>
    </div>
    <button class='btn'>ذخیره تنظیمات</button>
  </form>
</div>

<div class='card'>
  <h2>➕ افزودن کانال جدید</h2>
  <form method='post' action='/admin/channels/add' class='form-grid'>
    <div class='field'>
      <label>نوع کانال</label>
      <select name='channel_type' id='ch_type'>
        <option value='public'>کانال عمومی (@username)</option>
        <option value='private'>کانال خصوصی (chat_id + لینک دعوت)</option>
      </select>
    </div>
    <div class='field'>
      <label>شناسه کانال</label>
      <input name='chat_id' required placeholder='@mychannel یا -1001234567890' dir='ltr'>
      <div class='hint'>عمومی: @username — خصوصی: شناسه عددی مثل -1001234567890</div>
    </div>
    <div class='field'>
      <label>عنوان نمایشی روی دکمه (اختیاری)</label>
      <input name='title' maxlength='100' placeholder='مثلاً کانال اخبار سرویس'>
    </div>
    <div class='field'>
      <label>لینک دعوت (الزامی برای کانال خصوصی)</label>
      <input name='invite_link' dir='ltr' placeholder='https://t.me/+AbCdEfGhIjK'>
    </div>
    <div class='field'>
      <label>ترتیب نمایش (عدد کوچکتر = بالاتر)</label>
      <input name='sort_order' type='number' min='0' value='100'>
    </div>
    <div class='form-actions'>
      <button class='btn primary'>بررسی ادمین ربات و افزودن کانال</button>
    </div>
  </form>
</div>

<div class='card'>
  <h2>کانال‌های ثبت‌شده ({{ channels|length }})</h2>
  {% if channels %}
  <div class='table-wrap'>
    <table>
      <tr>
        <th>عنوان</th>
        <th>نوع</th>
        <th>شناسه</th>
        <th>لینک</th>
        <th>ترتیب</th>
        <th>وضعیت</th>
        <th>عملیات</th>
      </tr>
      {% for c in channels %}
      <tr>
        <td><strong>{{ c.title }}</strong></td>
        <td>{% if c.is_private %}<span class='badge info'>خصوصی</span>{% else %}<span class='badge'>عمومی</span>{% endif %}</td>
        <td><code dir='ltr'>{{ c.chat_id }}</code></td>
        <td>{% if c.invite_link %}<a href='{{ c.invite_link }}' target='_blank' rel='noopener noreferrer'>باز کردن ↗</a>{% else %}—{% endif %}</td>
        <td>{{ c.sort_order }}</td>
        <td>{% if c.active %}<span class='badge'>فعال</span>{% else %}<span class='badge off'>غیرفعال</span>{% endif %}</td>
        <td>
          <div class='actions'>
            <form method='post' action='/admin/channels/{{ c.id }}/toggle' style='display:inline'>
              <button class='btn secondary'>{% if c.active %}⏸ غیرفعال{% else %}✅ فعال{% endif %}</button>
            </form>
            <form method='post' action='/admin/channels/{{ c.id }}/delete' style='display:inline' onsubmit="return confirm('این کانال از فهرست عضویت اجباری حذف شود؟')">
              <button class='btn danger'>🗑 حذف</button>
            </form>
          </div>
        </td>
      </tr>
      {% endfor %}
    </table>
  </div>
  {% else %}
  <div class='empty'><div class='ic'>📢</div>هنوز هیچ کانال الزامی ثبت نشده است.</div>
  {% endif %}
</div>
""").render(channels=channels, global_enabled=global_enabled, cache_ttl=cache_ttl)
        title = "عضویت اجباری کانال‌ها"
    elif section=="gateways":
        card_number, card_owner = card_details()
        connection = get_db()
        try:
            provider_rows = connection.execute("SELECT id, key, title, enabled, config_json FROM payment_providers ORDER BY id").fetchall()
        finally:
            connection.close()
        providers = [dict(row) for row in provider_rows]
        body = _JINJA.from_string("""
<div class='card'><h2>💳 کارت‌به‌کارت</h2><p class='muted'>روش پیش‌فرض و همیشه فعال. این جزئیات روی رسید خرید نمایش داده می‌شود.</p>
<form method='post' action='/admin/gateways/card'>
<div class='field'><label>شماره کارت (۱۶ رقم)</label><input name='card_number' value='{{ card_number }}' inputmode='numeric' required></div>
<div class='field'><label>نام صاحب کارت</label><input name='card_owner' value='{{ card_owner }}' required></div>
<button class='btn primary'>ذخیره</button>
</form></div>
<div class='card'><h2>🌐 درگاه‌های دیگر (کریپتو و ...)</h2><p class='muted'>درگاه فعال در صفحه پرداخت ربات قبل از کارت‌به‌کارت نمایش داده می‌شود. پیکربندی به‌صورت JSON ذخیره می‌شود؛ کلیدها هرگز در لیست نمایش داده نمی‌شوند.</p>
<table class='table'><thead><tr><th>نام</th><th>کلید</th><th>وضعیت</th><th>عملیات</th></tr></thead><tbody>
{% for p in providers %}
<tr><td>{{ p.title }}</td><td><code>{{ p.key }}</code></td><td>{% if p.enabled %}<span class='pill ok'>فعال</span>{% else %}<span class='pill'>خاموش</span>{% endif %}</td>
<td><form method='post' action='/admin/gateways/provider/{{ p.id }}/toggle' style='display:inline'><button class='btn secondary'>{% if p.enabled %}خاموش کن{% else %}روشن کن{% endif %}</button></form>
<form method='post' action='/admin/gateways/provider/{{ p.id }}/delete' style='display:inline'><button class='btn danger'>حذف</button></form></td></tr>
{% else %}
<tr><td colspan='4' class='muted'>هنوز درگاهی اضافه نشده است.</td></tr>
{% endfor %}
</tbody></table>
<h3 style='margin-top:16px'>افزودن درگاه</h3>
<form method='post' action='/admin/gateways/provider/new'>
<div class='field'><label>کلید یکتا (مثل nowpayments)</label><input name='key' required pattern='[a-z0-9_-]+'></div>
<div class='field'><label>عنوان نمایشی</label><input name='title' required></div>
<div class='field'><label>پیکربندی JSON (مثل {"api_key": "..."})</label><textarea name='config_json' rows='3' placeholder='{}'></textarea></div>
<button class='btn primary'>افزودن</button>
</form></div>
""").render(card_number=card_number, card_owner=card_owner, providers=providers)
        title = "درگاه‌های پرداخت"
    elif section=="panels":
        rows=connection.execute("select id,name,base_url,active,subscription_url,api_token,panel_type from xui_panels order by id desc").fetchall()
        body=_JINJA.from_string("""<div class='card'><h2>پنل‌ها</h2><p class='muted'>افزودن، ویرایش، تست اتصال، inboundها و حذف پنل از همین بخش انجام می‌شود.</p><div class='actions'><a class='btn' href='/admin/panel/new'>＋ افزودن پنل</a><a class='btn secondary' href='/admin/category/new'>＋ افزودن دسته و انتخاب inbound</a><a class='btn secondary' href='/admin?section=panel-status'>📡 وضعیت و سلامت پنل‌ها</a></div></div>""" + "<div class='card'>" + "{{ table|safe }}" + "</div>").render(table=_JINJA.from_string("""{% if rows %}<div class='table-wrap'><table><tr><th>نام</th><th>نوع</th><th>آدرس</th><th>Subscription</th><th>وضعیت</th><th>عملیات</th></tr>{% for r in rows %}<tr><td>{{r['name']}}</td><td><span class='badge info'>{{{'xui':'3x-ui','pasarguard':'PasarGuard'}.get(r['panel_type'],'3x-ui')}}</span></td><td>{{r['base_url']}}</td><td>{% if r['subscription_url'] %}<span class='badge'>ثبت شده</span>{% else %}<span class='badge off'>ثبت نشده</span>{% endif %}</td><td>{% if r['active'] %}<span class='badge'>فعال</span>{% else %}<span class='badge off'>غیرفعال</span>{% endif %}</td><td><div class='actions'><a class='btn secondary' href='/admin/panel/{{r['id']}}'>مدیریت</a><a class='btn secondary' href='/admin/panel/{{r['id']}}/edit'>ویرایش</a><form method='post' action='/admin/panel/{{r['id']}}/delete' onsubmit="return confirm('این پنل و اتصال‌های وابسته غیرفعال شوند؟')"><button class='btn danger'>حذف</button></form></div></td></tr>{% endfor %}</table></div>{% else %}<div class='empty'><div class='ic'>🌐</div>هنوز پنلی ثبت نشده است.</div>{% endif %}""").render(rows=rows)); title="پنل‌ها"
    elif section=="products":
        ensure_product_columns(connection)
        prod_q = (request.query_params.get("q") or "").strip()[:60]
        try:
            rows=connection.execute("select products.*, categories.name as category_name from products left join categories on categories.id=products.category_id where products.category_id is not null order by products.sort_order asc, products.id desc").fetchall()
        except sqlite3.OperationalError:
            rows=connection.execute("select products.*, categories.name as category_name from products left join categories on categories.id=products.category_id where products.category_id is not null order by products.id desc").fetchall()
        rows = [dict(r) for r in rows]  # sqlite3.Row is read-only; the plan cells are added below
        if prod_q:
            ql = prod_q.lower()
            rows = [r for r in rows if ql in str(r.get("name") or "").lower() or ql in str(r.get("category_name") or "").lower()]
        for r in rows:
            r["sort_view"] = r.get("sort_order") if r.get("sort_order") is not None else 100
            if r.get("kind", "product") == "custom":
                r["plan_incomplete"] = r["max_volume_gb"] is None or r["max_days"] is None or r["price_per_gb"] is None
                r["plan_days"] = f"۱ تا {fa_number(r['max_days'])} روز" if r["max_days"] is not None else "—"
                r["plan_volume"] = (
                    f"{fa_number(r['volume_gb'])} تا {fa_number(r['max_volume_gb'])} گیگ" if r["max_volume_gb"] is not None else "—"
                )
                r["plan_rate"] = f"هر گیگ {fa_number(r['price_per_gb'])} تومان" if r["price_per_gb"] is not None else "—"
        page_rows, prod_page, prod_total_pages, prod_total = _paginate_items(rows, request.query_params.get("page"), per_page=25)
        prod_pager = _render_pager_html("/admin", prod_page, prod_total_pages, prod_total, {"section": "products", "q": prod_q})
        body=_JINJA.from_string("""<div class='card'><div class='section-head'><div><h2>محصولات</h2><p class='muted'>این تب فقط محصولات پنلی را مدیریت می‌کند؛ موجودی دستی و کانفیگ انباری در فروش استفاده نمی‌شود.<br>«کانفیگ دلخواه» یک قلم جدا است: مشتری حجم را بین حداقل و حداکثر و مدت را تا حداکثر روز انتخاب می‌کند. قیمت = حجم × قیمت هر گیگ؛ بیش از ۳۰ روز، به ازای هر ۳۰ روزِ اضافه درصدِ تخفیف از کل مبلغ کم می‌شود. ته لیست خرید ربات نمایش داده می‌شود.</p></div></div><div class='actions' style='margin-top:10px'><a class='btn' href='/admin/product/new'>＋ ساخت محصول پنلی</a><a class='btn' href='/admin/custom-plan/new'>＋ افزودن کانفیگ دلخواه</a><a class='btn secondary' href='/admin/test'>تنظیم سرویس تست</a></div><form method='get' action='/admin' class='inline-bar' style='margin-top:12px'><input type='hidden' name='section' value='products'><input name='q' value='{{ q }}' placeholder='جستجو نام محصول یا دسته...' style='flex:1;min-width:200px'><button class='btn secondary' type='submit'>🔍 جستجو</button>{% if q %}<a class='btn secondary' href='/admin?section=products'>پاک‌کردن</a>{% endif %}</form></div><div class='card'>{% if rows %}<div class='table-wrap'><table><tr><th>نام</th><th>مدت</th><th>حجم</th><th>قیمت</th><th>دسته / مدل inbound</th><th>وضعیت</th><th>عملیات</th></tr>{% for r in rows %}<tr><td>{{r['name']}}{% if r['kind']=='custom' %} <span class='badge'>کانفیگ دلخواه</span>{% if r['plan_incomplete'] %} <span class='badge off'>نیاز به تکمیل</span>{% endif %}{% endif %}</td>{% if r['kind']=='custom' %}<td>{{r['plan_days']}}</td><td>{{r['plan_volume']}}</td><td>{{r['plan_rate']}}</td>{% else %}<td>{{r['duration_days']}} روز</td><td>{{r['volume_gb']}} GB</td><td>{{r['price']}}</td>{% endif %}<td>{{r['category_name'] or '—'}}</td><td>{% if r['active'] %}<span class='badge'>فعال</span>{% else %}<span class='badge off'>غیرفعال</span>{% endif %}</td><td><div class='actions'><form method='post' action='/admin/product/{{r['id']}}/sort' class='sort-form'><input name='sort_order' type='number' min='0' step='1' value="{{r['sort_view']}}" title='ترتیب نمایش'><button class='btn secondary' title='ذخیره ترتیب'>↕</button></form><a class='btn secondary' href='/admin/product/{{r['id']}}/edit'>✏️ ویرایش</a><form method='post' action='/admin/product/{{r['id']}}/delete' onsubmit="return confirm('محصول حذف شود؟ سفارش‌های قبلی حفظ می‌شوند.')"><button class='btn danger'>حذف</button></form></div></td></tr>{% endfor %}</table></div>{{ pager|safe }}{% else %}<div class='empty'><div class='ic'>🛍</div>{% if q %}محصولی مطابق جستجو پیدا نشد.{% else %}هنوز محصولی ساخته نشده است.{% endif %}</div>{% endif %}</div>""").render(rows=page_rows, q=prod_q, pager=prod_pager); title="ساخت و مدیریت Config"
    elif section=="public-products":
        rows=connection.execute("select products.*, categories.name as category_name from products join categories on categories.id=products.category_id join xui_panels on xui_panels.id=categories.panel_id where products.active=1 and categories.active=1 and xui_panels.active=1 order by products.id desc").fetchall()
        body=_JINJA.from_string("""<div class='card'><h2>محصولات قابل نمایش برای کاربر</h2><p class='muted'>فقط محصولاتی که کاربر می‌تواند ببیند و بخرد؛ همه از پنل‌های متصل ساخته می‌شوند.</p><div class='table-wrap'><table><tr><th>نام</th><th>مدت</th><th>حجم</th><th>قیمت</th><th>مدل پنل</th></tr>{% for r in rows %}<tr><td>{{r['name']}}</td><td>{{r['duration_days']}} روز</td><td>{{r['volume_gb']}} GB</td><td>{{r['price']}}</td><td>{{r['category_name']}}</td></tr>{% else %}<tr><td colspan='5'>محصول فعالی برای فروش وجود ندارد.</td></tr>{% endfor %}</table></div></div>""").render(rows=rows); title="محصولات قابل نمایش برای کاربر"
    elif section=="panel-status":
        rows=connection.execute("select id,name,base_url,active,subscription_url,api_token,panel_type from xui_panels order by id desc").fetchall()
        status_rows=[]
        for panel in rows:
            try:
                snapshot=await fetch_panel_status(dict(panel))
            except Exception as error:
                print(f"panel status check failed for panel {panel['id']} ({panel['name']}): {type(error).__name__}: {error}")
                snapshot={"reachable": False, "latency_ms": None, "api": "offline", "server_status": None, "inbounds": [], "error": "بررسی وضعیت پنل با خطای داخلی مواجه شد."}
            status_rows.append({"panel": panel, "status": snapshot, "text": panel_status_text(panel, snapshot)})
        body=_JINJA.from_string("""<div class='card'><h2>وضعیت و سلامت پنل‌ها</h2><p class='muted'>Ping شبکه، دسترسی پایه و اطلاعات عمومی سلامت نمایش داده می‌شود؛ API Token هرگز نمایش داده نمی‌شود.</p></div><div class='card'><div class='table-wrap'><table><tr><th>پنل</th><th>آدرس</th><th>وضعیت سرور</th><th>Ping</th><th>API</th><th>جزئیات</th></tr>{% for item in rows %}<tr><td>{{item['panel']['name']}}</td><td>{{item['panel']['base_url']}}</td><td>{% if item['status']['reachable'] %}<span class='badge'>آنلاین</span>{% else %}<span class='badge off'>آفلاین</span>{% endif %}</td><td>{{item['status']['latency_ms'] or '—'}} {% if item['status']['latency_ms'] %}ms{% endif %}</td><td>{{item['status']['api']}}</td><td>{{item['status']['error'] or 'اتصال TCP برقرار است'}}</td></tr>{% else %}<tr><td colspan='6'>پنلی ثبت نشده است.</td></tr>{% endfor %}</table></div></div>""").render(rows=status_rows); title="وضعیت پنل‌ها"
    elif section=="orders":
        status_filter = (request.query_params.get("status") or "all").strip().lower()
        status_labels = {
            "approved": ("تأییدشده", "ok"),
            "pending": ("در انتظار", "info"),
            "rejected": ("ردشده", "bad"),
            "expired": ("منقضی", "off"),
            "cancelled": ("لغوشده", "off"),
        }
        if status_filter != "all" and status_filter not in status_labels:
            status_filter = "all"
        q_ord = (request.query_params.get("q") or "").strip()[:60]
        where_parts = []
        params: list = []
        if status_filter != "all":
            where_parts.append("o.status = ?")
            params.append(status_filter)
        if q_ord:
            like = f"%{q_ord}%"
            where_parts.append("(CAST(o.id AS TEXT) LIKE ? OR CAST(o.telegram_id AS TEXT) LIKE ? OR COALESCE(u.username,'') LIKE ? OR COALESCE(u.first_name,'') LIKE ? OR COALESCE(p.name,'') LIKE ? OR COALESCE(o.discount_code,'') LIKE ?)")
            params.extend([like, like, like, like, like, like])
        where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        order_rows = connection.execute(
            f"SELECT o.id, o.telegram_id, o.status, o.amount, o.discount_code, o.discount_amount, o.created_at, "
            f"p.name AS product_name, u.username, u.first_name "
            f"FROM orders o LEFT JOIN products p ON p.id = o.product_id "
            f"LEFT JOIN users u ON u.telegram_id = o.telegram_id{where_sql} ORDER BY o.id DESC",
            tuple(params),
        ).fetchall()
        orders_list = [dict(r) for r in order_rows]
        page_orders, ord_page, ord_total_pages, ord_total = _paginate_items(orders_list, request.query_params.get("page"), per_page=25)
        ord_pager = _render_pager_html("/admin", ord_page, ord_total_pages, ord_total, {"section": "orders", "status": status_filter, "q": q_ord})
        body = _JINJA.from_string("""<div class='card'><div class='section-head'><div><h2>🧾 مدیریت سفارش‌ها</h2><p class='muted'>مشاهده، فیلتر و جستجوی سفارش‌های ثبت‌شده کاربران.</p></div></div><form method='get' action='/admin' class='inline-bar' style='margin-top:12px'><input type='hidden' name='section' value='orders'><select name='status'><option value='all' {% if status_filter=='all' %}selected{% endif %}>همه وضعیت‌ها</option>{% for k,lbl in status_labels.items() %}<option value='{{k}}' {% if status_filter==k %}selected{% endif %}>{{lbl[0]}}</option>{% endfor %}</select><input name='q' value='{{ q }}' placeholder='جستجو شناسه سفارش، کاربر، محصول یا کد تخفیف...' style='flex:1;min-width:200px'><button class='btn secondary' type='submit'>🔍 فیلتر</button>{% if q or status_filter!='all' %}<a class='btn secondary' href='/admin?section=orders'>پاک‌کردن</a>{% endif %}</form></div><div class='card'>{% if rows %}<div class='table-wrap'><table><tr><th>#</th><th>کاربر</th><th>محصول</th><th>مبلغ</th><th>تخفیف</th><th>وضعیت</th><th>تاریخ</th></tr>{% for o in rows %}{% set st = status_labels.get(o.status, (o.status, 'off')) %}<tr><td>#{{ o.id }}</td><td><a href='/admin/user/{{ o.telegram_id }}'>{{ o.first_name or o.username or o.telegram_id }}</a>{% if o.username %}<br><small class='muted'>@{{ o.username }}</small>{% endif %}</td><td>{{ o.product_name or '—' }}</td><td>{{ o.amount }}</td><td>{% if o.discount_code %}<code>{{ o.discount_code }}</code>{% if o.discount_amount %}<br><small class='muted'>-{{ o.discount_amount }}</small>{% endif %}{% else %}—{% endif %}</td><td><span class='pill {{ st[1] }}'>{{ st[0] }}</span></td><td>{{ o.created_at }}</td></tr>{% endfor %}</table></div>{{ pager|safe }}{% else %}<div class='empty'><div class='ic'>🧾</div>سفارشی مطابق فیلتر پیدا نشد.</div>{% endif %}</div>""").render(rows=page_orders, status_filter=status_filter, status_labels=status_labels, q=q_ord, pager=ord_pager)
        title = "سفارش‌ها"
    elif section=="users":
        q_user = (request.query_params.get("q") or "").strip()[:60]
        if q_user:
            like = f"%{q_user}%"
            rows=connection.execute("select * from users where cast(telegram_id as text) like ? or coalesce(username,'') like ? or coalesce(first_name,'') like ? order by id desc", (like, like, like)).fetchall()
        else:
            rows=connection.execute("select * from users order by id desc").fetchall()
        all_users = [dict(r) for r in rows]
        page_users, usr_page, usr_total_pages, usr_total = _paginate_items(all_users, request.query_params.get("page"), per_page=25)
        usr_pager = _render_pager_html("/admin", usr_page, usr_total_pages, usr_total, {"section": "users", "q": q_user})
        body=_JINJA.from_string("""<div class='card'><div class='section-head'><div><h2>مدیریت کاربران</h2><p class='muted'>جستجو و مدیریت موجودی کاربران ربات.</p></div></div><form method='get' action='/admin' class='inline-bar' style='margin-top:12px'><input type='hidden' name='section' value='users'><input name='q' value='{{ q }}' placeholder='جستجو با آیدی تلگرام، یوزرنیم یا نام...' style='flex:1;min-width:200px'><button class='btn secondary' type='submit'>🔍 جستجو</button>{% if q %}<a class='btn secondary' href='/admin?section=users'>پاک‌کردن</a>{% endif %}</form></div><div class='card'>{% if rows %}<div class='table-wrap'><table><tr><th>تلگرام</th><th>نام کاربری</th><th>نام</th><th>موجودی</th><th>عملیات</th></tr>{% for r in rows %}<tr><td>{{r['telegram_id']}}</td><td>{{r['username'] or '—'}}</td><td>{{r['first_name'] or '—'}}</td><td>{{r['balance']}}</td><td><a class='btn secondary' href='/admin/user/{{r['telegram_id']}}'>مشاهده و مدیریت</a></td></tr>{% endfor %}</table></div>{{ pager|safe }}{% else %}<div class='empty'><div class='ic'>👥</div>{% if q %}کاربری مطابق جستجو پیدا نشد.{% else %}کاربری ثبت نشده است.{% endif %}</div>{% endif %}</div>""").render(rows=page_users, q=q_user, pager=usr_pager); title="کاربران"
    elif section=="home":
        layout=get_home_layout()
        rows=home_layout_rows(layout)
        body=_JINJA.from_string("""<div class='card'><h2>چیدمان دکمه‌های ربات</h2><p class='muted'>هر ردیف را جداگانه می‌بینی. دکمه‌ها را بکش و دقیقاً در جای دلخواه همان ردیف یا بین ردیف‌ها رها کن.</p><form method='post' action='/admin/home-layout' onsubmit="document.getElementById('rows').value=[...document.querySelectorAll('.layout-row')].map(function(row){return [...row.querySelectorAll('.layout-btn')].map(function(x){return x.dataset.key}).join(',')}).filter(Boolean).join('|')"><div id='layout' class='layout-list'>{% for row in rows %}<div class='layout-row' data-row><div class='row-label'>ردیف {{loop.index}}</div>{% for key in row %}<button type='button' class='layout-btn' draggable='true' data-key='{{key}}'>{{labels[key]}} <span class='handle'>↕</span></button>{% endfor %}</div>{% endfor %}</div><input type='hidden' id='rows' name='rows'><div class='field' style='max-width:220px'><label>تعداد ستون پیش‌فرض</label><select name='columns'><option value='1' {% if columns==1 %}selected{% endif %}>۱</option><option value='2' {% if columns==2 %}selected{% endif %}>۲</option><option value='3' {% if columns==3 %}selected{% endif %}>۳</option></select></div><div class='form-actions' style='margin-top:14px'><button class='btn'>ذخیره جایگذاری</button></div></form></div>""").render(rows=rows, labels=HOME_BUTTONS, columns=layout['columns']); title="جایگذاری دکمه‌های Bot"
    elif section == "discounts":
        filter_status = (request.query_params.get("status") or "all").strip().lower()
        if filter_status not in ("all", "active", "inactive", "expired", "scheduled", "exhausted"):
            filter_status = "all"
        search_q = (request.query_params.get("q") or "").strip()[:60]
        sort_by = (request.query_params.get("sort") or "newest").strip().lower()
        if sort_by not in ("newest", "most_used", "expiring_soon", "oldest"):
            sort_by = "newest"
        stats_d = discounts_mod.get_discount_summary_stats(get_db)
        codes = discounts_mod.list_discount_codes(
            get_db,
            filter_status=filter_status,
            search=search_q,
            sort_by=sort_by,
            calendar="jalali",
        )
        prod_rows = connection.execute(
            "SELECT id, name FROM products WHERE category_id IS NOT NULL ORDER BY sort_order ASC, id DESC"
        ).fetchall()
        all_products = [{"id": r["id"], "name": r["name"]} for r in prod_rows]
        prod_map = {p["id"]: p["name"] for p in all_products}
        for c in codes:
            c["allowed_names"] = [prod_map.get(pid, f"#{pid}") for pid in c.get("allowed_ids_list", [])]
        body = _JINJA.from_string("""
<div class='card'>
  <div class='section-head'>
    <div>
      <h2>🏷 مدیریت کدهای تخفیف</h2>
      <p class='muted'>کد تخفیف درصدی یا مبلغ ثابت بسازید، به‌صورت دسته‌ای تولید کنید و آمار مصرف را ببینید. مصرف کد فقط پس از تأیید پرداخت نهایی می‌شود و در لغو/رد/انقضا خودکار آزاد می‌گردد.</p>
    </div>
    <div class='actions'>
      <a class='btn secondary' href='/admin/discounts/export?status={{ filter_status }}&q={{ search_q }}'>⬇️ خروجی CSV</a>
    </div>
  </div>
  <div class='grid' style='margin-top:14px'>
    <div class='stat'><div class='ic'>🏷</div><small>کل کدها</small><b>{{ stats.total_codes }}</b></div>
    <div class='stat'><div class='ic'>✅</div><small>کدهای فعال</small><b>{{ stats.active_codes }}</b></div>
    <div class='stat'><div class='ic'>🧾</div><small>کل مصرف‌شده</small><b>{{ stats.total_redemptions }}</b></div>
    <div class='stat'><div class='ic'>💰</div><small>مجموع تخفیف</small><b>{{ "{:,.0f}".format(stats.total_discount_given) }} تومان</b></div>
  </div>
</div>

<div class='card'>
  <h2>➕ ساخت کد تخفیف جدید</h2>
  <form method='post' action='/admin/discounts/create' class='form-grid'>
    <div class='field'>
      <label>نوع ساخت</label>
      <select name='mode' id='dc_mode'>
        <option value='single'>کد تکی (دستی یا تصادفی)</option>
        <option value='batch'>تولید دسته‌ای (N کد یکتا با پیشوند)</option>
      </select>
    </div>
    <div class='field' id='dc_code_box'>
      <label>کد تخفیف (خالی بگذارید تا تصادفی ساخته شود)</label>
      <input name='code' dir='ltr' maxlength='40' placeholder='مثلاً WELCOME20 یا خالی'>
    </div>
    <div class='field' id='dc_prefix_box' style='display:none'>
      <label>پیشوند کدهای دسته‌ای (اختیاری)</label>
      <input name='prefix' dir='ltr' maxlength='16' placeholder='مثلاً NOROOZ یا VIP'>
    </div>
    <div class='field' id='dc_count_box' style='display:none'>
      <label>تعداد کد (۱ تا ۲۰۰)</label>
      <input name='batch_count' type='number' min='1' max='200' value='10'>
    </div>
    <div class='field'>
      <label>نوع تخفیف</label>
      <select name='discount_type'>
        <option value='percent'>درصدی (٪)</option>
        <option value='fixed'>مبلغ ثابت (تومان)</option>
      </select>
    </div>
    <div class='field'>
      <label>مقدار تخفیف</label>
      <input name='discount_value' type='number' step='any' min='1' required placeholder='مثلاً 20 یا 50000'>
    </div>
    <div class='field'>
      <label>سقف مبلغ تخفیف (برای درصدی، اختیاری)</label>
      <input name='max_discount_amount' type='number' step='any' min='0' placeholder='مثلاً 100000'>
    </div>
    <div class='field'>
      <label>حداقل مبلغ سفارش (تومان، اختیاری)</label>
      <input name='min_order_amount' type='number' step='any' min='0' value='0'>
    </div>
    <div class='field'>
      <label>سقف استفاده کل (اختیاری = نامحدود)</label>
      <input name='usage_limit_total' type='number' min='1' placeholder='مثلاً 100'>
    </div>
    <div class='field'>
      <label>سقف استفاده هر کاربر (اختیاری = نامحدود)</label>
      <input name='usage_limit_per_user' type='number' min='1' value='1'>
    </div>
    <div class='field'>
      <label>تاریخ و ساعت شروع (شمسی یا میلادی، اختیاری)</label>
      <input name='starts_at' dir='ltr' placeholder='1405-09-25 00:00 یا 2026-12-20'>
    </div>
    <div class='field'>
      <label>تاریخ و ساعت انقضا (شمسی یا میلادی، اختیاری)</label>
      <input name='expires_at' dir='ltr' placeholder='1405-12-29 23:59 یا 2027-03-20'>
    </div>
    <div class='field'>
      <label>محدود به محصولات خاص (اختیاری = همه محصولات)</label>
      <select name='allowed_product_ids' multiple size='4'>
        {% for p in all_products %}
        <option value='{{ p.id }}'>#{{ p.id }} — {{ p.name }}</option>
        {% endfor %}
      </select>
      <div class='hint'>با نگه‌داشتن Ctrl/Cmd چند محصول انتخاب کنید. اگر هیچ‌کدام انتخاب نشود برای همه محصولات است.</div>
    </div>
    <div class='field'>
      <label>محدودیت کاربر</label>
      <label class='switch-row'><input type='checkbox' name='new_users_only' value='1'><span>فقط اولین خرید (کاربران جدید)</span></label>
      <label class='switch-row' style='margin-top:6px'><input type='checkbox' name='active' value='1' checked><span>فعال باشد</span></label>
    </div>
    <div class='field' style='grid-column:1/-1'>
      <label>یادداشت داخلی ادمین (اختیاری)</label>
      <input name='note' maxlength='250' placeholder='مثلاً کمپین افتتاحیه کانال'>
    </div>
    <div class='form-actions'>
      <button class='btn primary'>ساخت کد تخفیف</button>
    </div>
  </form>
</div>

<div class='card'>
  <div class='section-head'>
    <h2>فهرست کدهای تخفیف ({{ codes|length }})</h2>
    <form method='get' action='/admin' class='inline-bar'>
      <input type='hidden' name='section' value='discounts'>
      <input name='q' value='{{ search_q }}' placeholder='جستجو کد یا یادداشت...' style='max-width:200px'>
      <select name='status'>
        <option value='all' {% if filter_status=='all' %}selected{% endif %}>همه وضعیت‌ها</option>
        <option value='active' {% if filter_status=='active' %}selected{% endif %}>فعال</option>
        <option value='inactive' {% if filter_status=='inactive' %}selected{% endif %}>غیرفعال</option>
        <option value='scheduled' {% if filter_status=='scheduled' %}selected{% endif %}>زمان‌بندی‌شده</option>
        <option value='expired' {% if filter_status=='expired' %}selected{% endif %}>منقضی</option>
        <option value='exhausted' {% if filter_status=='exhausted' %}selected{% endif %}>تکمیل‌شده</option>
      </select>
      <select name='sort'>
        <option value='newest' {% if sort_by=='newest' %}selected{% endif %}>جدیدترین</option>
        <option value='most_used' {% if sort_by=='most_used' %}selected{% endif %}>پرمصرف‌ترین</option>
        <option value='expiring_soon' {% if sort_by=='expiring_soon' %}selected{% endif %}>نزدیک‌ترین انقضا</option>
      </select>
      <button class='btn secondary'>اعمال فیلتر</button>
    </form>
  </div>
  {% if codes %}
  <div class='table-wrap'>
    <table>
      <tr>
        <th>کد</th>
        <th>تخفیف</th>
        <th>استفاده / سقف</th>
        <th>محدودیت‌ها</th>
        <th>اعتبار</th>
        <th>وضعیت</th>
        <th>عملیات</th>
      </tr>
      {% for c in codes %}
      <tr>
        <td>
          <code dir='ltr'><strong>{{ c.code }}</strong></code>
          {% if c.note %}<div class='muted' style='font-size:12px'>{{ c.note }}</div>{% endif %}
        </td>
        <td>
          {% if c.discount_type == 'percent' %}
            <span class='badge info'>{{ c.discount_value|round(2) }}٪</span>
            {% if c.max_discount_amount %}<div class='muted' style='font-size:12px'>سقف {{ "{:,.0f}".format(c.max_discount_amount) }}</div>{% endif %}
          {% else %}
            <span class='badge'>{{ "{:,.0f}".format(c.discount_value) }} تومان</span>
          {% endif %}
        </td>
        <td>
          <strong>{{ c.used_count }}</strong>
          {% if c.usage_limit_total is not none %}/ {{ c.usage_limit_total }}{% else %}/ ∞{% endif %}
          {% if c.reserved_count %}<div class='muted' style='font-size:12px'>رزرو فعال: {{ c.reserved_count }}</div>{% endif %}
          {% if c.total_discount_given %}<div class='muted' style='font-size:12px'>{{ "{:,.0f}".format(c.total_discount_given) }} ت</div>{% endif %}
        </td>
        <td style='font-size:12px'>
          {% if c.usage_limit_per_user %}<div>هر کاربر: {{ c.usage_limit_per_user }}×</div>{% endif %}
          {% if c.min_order_amount %}<div>حداقل: {{ "{:,.0f}".format(c.min_order_amount) }} ت</div>{% endif %}
          {% if c.new_users_only %}<div><span class='badge info'>اولین خرید</span></div>{% endif %}
          {% if c.allowed_names %}<div>محصولات: {{ c.allowed_names|join('، ') }}</div>{% endif %}
        </td>
        <td style='font-size:12px' dir='ltr'>
          {% if c.starts_at %}<div>از: {{ c.starts_at_display }}</div>{% endif %}
          {% if c.expires_at %}<div>تا: {{ c.expires_at_display }}</div>{% endif %}
          {% if not c.starts_at and not c.expires_at %}نامحدود{% endif %}
        </td>
        <td>
          {% if c.status_key == 'active' %}<span class='badge'>فعال</span>
          {% elif c.status_key == 'inactive' %}<span class='badge off'>غیرفعال</span>
          {% elif c.status_key == 'expired' %}<span class='badge off'>منقضی</span>
          {% elif c.status_key == 'exhausted' %}<span class='badge off'>تکمیل‌شده</span>
          {% elif c.status_key == 'scheduled' %}<span class='badge info'>زمان‌بندی</span>
          {% endif %}
        </td>
        <td>
          <div class='actions'>
            <form method='post' action='/admin/discounts/{{ c.id }}/toggle' style='display:inline'>
              <button class='btn secondary'>{% if c.active %}⏸ غیرفعال{% else %}✅ فعال{% endif %}</button>
            </form>
            <form method='post' action='/admin/discounts/{{ c.id }}/delete' style='display:inline' onsubmit="return confirm('این کد تخفیف حذف/غیرفعال شود؟')">
              <button class='btn danger'>🗑</button>
            </form>
          </div>
        </td>
      </tr>
      {% endfor %}
    </table>
  </div>
  {% else %}
  <div class='empty'><div class='ic'>🏷</div>هیچ کد تخفیفی با این فیلتر پیدا نشد.</div>
  {% endif %}
</div>
<script>(function(){var m=document.getElementById('dc_mode');if(!m)return;function sync(){var b=m.value==='batch';document.getElementById('dc_code_box').style.display=b?'none':'';document.getElementById('dc_prefix_box').style.display=b?'':'none';document.getElementById('dc_count_box').style.display=b?'':'none';}m.addEventListener('change',sync);sync();})();</script>
""").render(
            stats=stats_d,
            codes=codes,
            all_products=all_products,
            filter_status=filter_status,
            search_q=search_q,
            sort_by=sort_by,
        )
        title = "کد تخفیف"
    elif section == "usage_card":
        card_settings, _ = usage_card_mod.load_card_settings_from_db(get_bot_setting)
        detected_brand, detected_source = await detect_panel_vpn_name()
        if not detected_brand:
            configured_brand = (get_bot_setting(BRAND_SETTING, "") or "").strip()[:BRAND_MAX_LENGTH].strip()
            if configured_brand and configured_brand != BRAND_DEFAULT:
                detected_brand, detected_source = configured_brand, "web_panel"
        if detected_source == "panel_api":
            source_hint = f"تشخیص خودکار از API پنل: {detected_brand}"
        elif detected_source == "subscription_page":
            source_hint = f"تشخیص خودکار از صفحه اشتراک: {detected_brand}"
        elif detected_source == "panel_name":
            source_hint = f"تشخیص خودکار از نام پنل: {detected_brand}"
        elif detected_source == "web_panel":
            source_hint = f"از نام برند وب‌پنل: {detected_brand}"
        else:
            source_hint = "هنوز پنل یا نام برندی ثبت نشده است؛ در صورت خالی‌بودن، نام از پنل تشخیص داده می‌شود."
        preview_ts = int(time.time())
        has_custom_logo = usage_card_mod.find_custom_logo_path(_usage_card_logo_dir()) is not None
        logo_thumb_url = f"/admin/usage-card/logo?t={preview_ts}" if has_custom_logo else BRAND_LOGO_URI
        body = _JINJA.from_string("""
<div class='card'>
  <div class='section-head'>
    <div>
      <h2>🖼 تنظیمات تصویر کارت مصرف اشتراک</h2>
      <p class='muted'>ظاهر، نام نمایشی گوشه بالا-راست، لوگوی اختصاصی، بنر اطلاع‌رسانی، اعداد و تقویم کارت مصرفی که کاربران دریافت می‌کنند را از اینجا تنظیم کنید.</p>
    </div>
  </div>
  <div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:20px;align-items:start;margin-top:14px'>
    <form method='post' action='/admin/usage-card/save' enctype='multipart/form-data' class='form-grid' id='uc_form'>
      <div class='field'>
        <label>وضعیت ارسال تصویر کارت مصرف</label>
        <select name='enabled' id='uc_enabled'>
          <option value='1' {% if s.enabled %}selected{% endif %}>روشن (ارسال تصویر کارت مصرف)</option>
          <option value='0' {% if not s.enabled %}selected{% endif %}>خاموش (فقط متن ساده)</option>
        </select>
      </div>
      <div class='field'>
        <label>نام نمایشی گوشه بالا-راست کارت (خالی = تشخیص خودکار از پنل)</label>
        <input name='brand_name' id='uc_brand_name' maxlength='48' value='{{ brand_input }}' placeholder='{{ default_brand }}'>
        <div class='hint'>{{ source_hint }}</div>
      </div>
      <div class='field' style='grid-column:1/-1'>
        <label>آپلود لوگوی اختصاصی کارت مصرف (PNG / JPG / WebP — حداکثر ۲ مگابایت)</label>
        <div style='display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-top:6px'>
          <div style='width:60px;height:60px;border-radius:14px;border:1px solid rgba(255,255,255,0.16);background:rgba(255,255,255,0.05);display:flex;align-items:center;justify-content:center;overflow:hidden;flex-shrink:0'>
            <img id='uc_logo_thumb' src='{{ logo_thumb_url }}' alt='لوگو' style='max-width:52px;max-height:52px;object-fit:contain' onerror="this.style.display='none'">
          </div>
          <div style='flex:1;min-width:200px;display:flex;flex-direction:column;gap:8px'>
            <input type='file' name='logo_file' id='uc_logo_file' accept='.png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp'>
            <div class='hint'>در صورت آپلود نکردن، لوگوی پیش‌فرض نمایش داده می‌شود. پس از انتخاب فایل، روی «ذخیره تنظیمات» بزنید.</div>
            {% if has_custom_logo %}
            <div>
              <button class='btn secondary' type='submit' formaction='/admin/usage-card/logo/delete' formnovalidate style='padding:6px 12px;font-size:12px'>🗑 حذف لوگوی اختصاصی (بازگشت به پیش‌فرض)</button>
            </div>
            {% endif %}
          </div>
        </div>
      </div>
      <div class='field'>
        <label>متن بنر اطلاع‌رسانی (خالی = مخفی)</label>
        <input name='notice_text' id='uc_notice_text' maxlength='90' value='{{ s.notice_text }}' placeholder='مثلاً: روزانه آپدیت می‌شود'>
      </div>
      <div class='field'>
        <label>نمایش لوگو در هدر</label>
        <select name='show_logo' id='uc_show_logo'>
          <option value='1' {% if s.show_logo %}selected{% endif %}>نمایش لوگو</option>
          <option value='0' {% if not s.show_logo %}selected{% endif %}>مخفی‌کردن لوگو</option>
        </select>
      </div>
      <div class='field'>
        <label>نمایش چیپ زبان در هدر</label>
        <select name='show_lang_chip' id='uc_show_lang_chip'>
          <option value='0' {% if not s.show_lang_chip %}selected{% endif %}>مخفی</option>
          <option value='1' {% if s.show_lang_chip %}selected{% endif %}>نمایش چیپ زبان</option>
        </select>
      </div>
      <div class='field'>
        <label>اعداد</label>
        <select name='digits' id='uc_digits'>
          <option value='fa' {% if s.digits == 'fa' %}selected{% endif %}>فارسی (۰۱۲۳۴۵۶۷۸۹)</option>
          <option value='en' {% if s.digits == 'en' %}selected{% endif %}>انگلیسی (0123456789)</option>
        </select>
      </div>
      <div class='field'>
        <label>تقویم تاریخ انقضا</label>
        <select name='calendar' id='uc_calendar'>
          <option value='jalali' {% if s.calendar == 'jalali' %}selected{% endif %}>جلالی (شمسی)</option>
          <option value='gregorian' {% if s.calendar == 'gregorian' %}selected{% endif %}>میلادی</option>
        </select>
      </div>
      <div class='field'>
        <label>رنگ تأکید اختیاری (Hex — خالی = خودکار بر اساس درصد باقی‌مانده)</label>
        <input name='accent_color' id='uc_accent_color' dir='ltr' maxlength='7' value='{{ s.accent_color }}' placeholder='#5ce8ff'>
      </div>
      <div class='form-actions' style='grid-column:1/-1;display:flex;gap:10px;flex-wrap:wrap'>
        <button class='btn' type='submit'>💾 ذخیره تنظیمات</button>
        <button class='btn secondary' type='button' onclick='ucRefreshPreview()'>👁 بروزرسانی پیش‌نمایش</button>
      </div>
    </form>
    <div style='text-align:center'>
      <div class='muted' style='margin-bottom:8px'>پیش‌نمایش زنده کارت مصرف</div>
      <img id='uc_preview_img' src='/admin/usage-card/preview.png?t={{ preview_ts }}' alt='پیش‌نمایش کارت مصرف' style='max-width:340px;width:100%;border-radius:18px;border:1px solid rgba(255,255,255,0.16);box-shadow:0 12px 32px rgba(0,0,0,0.45)'>
    </div>
  </div>
</div>
<script>
function ucRefreshPreview(){
  var f=document.getElementById('uc_form');
  if(!f)return;
  var fd=new FormData(f);
  var p=new URLSearchParams();
  fd.forEach(function(v,k){if(k!=='csrf_token'&&k!=='logo_file')p.set(k,String(v));});
  var img=document.getElementById('uc_preview_img');
  if(img){img.src='/admin/usage-card/preview.png?'+p.toString()+'&t='+Date.now();}
}
</script>
""").render(
            s=card_settings,
            brand_input=(get_bot_setting("usage_card_brand_name", "") or "").strip(),
            default_brand=detected_brand or "تشخیص خودکار از پنل",
            source_hint=source_hint,
            preview_ts=preview_ts,
            has_custom_logo=has_custom_logo,
            logo_thumb_url=logo_thumb_url,
        )
        title = "کارت مصرف"
    else:
        recent_orders = connection.execute(
            "SELECT o.id, o.telegram_id, o.status, o.amount, o.created_at, p.name AS product_name, u.username, u.first_name "
            "FROM orders o LEFT JOIN products p ON p.id = o.product_id "
            "LEFT JOIN users u ON u.telegram_id = o.telegram_id ORDER BY o.id DESC LIMIT 6"
        ).fetchall()
        recent_orders = [dict(r) for r in recent_orders]
        status_labels = {
            "approved": ("تأییدشده", "ok"),
            "pending": ("در انتظار", "info"),
            "rejected": ("ردشده", "bad"),
            "expired": ("منقضی", "off"),
            "cancelled": ("لغوشده", "off"),
        }
        body=_JINJA.from_string("""<div class='grid'>{% for k,v in stats.items() %}<div class='stat'><div class='ic'>{% if k=='users' %}👥{% elif k=='products' %}🛍{% elif k=='panels' %}🌐{% else %}✅{% endif %}</div><small>{{{'users':'کاربران','products':'محصولات فعال','panels':'پنل‌های فعال','orders':'اشتراک‌های تحویل‌شده'}[k]}}</small><b>{{v}}</b></div>{% endfor %}</div><div class='card'><h2>دسترسی سریع</h2><div class='quick'><a href='/admin?section=panels'>🌐 پنل‌ها</a><a href='/admin?section=products'>🛍 محصولات</a><a href='/admin?section=orders'>🧾 سفارش‌ها</a><a href='/admin?section=users'>👥 کاربران</a></div></div><div class='card'><h2>فروش ۷ روز اخیر</h2>{% if sales_max > 0 %}<div class='spark'>{% for d in sales %}<div class='spark-col' title='{{ d.date }}: {{ d.total }} تومان ({{ d.count }} سفارش)'><div class='spark-bar' style='height: {{ (d.total / sales_max * 100) | round(0, 'floor') | int }}%'></div><small>{{ d.label }}</small></div>{% endfor %}</div><p class='muted'>مجموع هفته: {{ sales_week_total }} تومان</p>{% else %}<p class='muted'>هنوز فروشی در این هفته ثبت نشده است.</p>{% endif %}</div><div class='card'><div class='section-head'><h2>آخرین سفارش‌ها</h2><a class='btn secondary' href='/admin?section=orders'>مشاهده همه</a></div>{% if recent_orders %}<div class='table-wrap'><table><tr><th>#</th><th>کاربر</th><th>محصول</th><th>مبلغ</th><th>وضعیت</th></tr>{% for o in recent_orders %}{% set st = status_labels.get(o.status, (o.status, 'off')) %}<tr><td>#{{ o.id }}</td><td><a href='/admin/user/{{ o.telegram_id }}'>{{ o.first_name or o.username or o.telegram_id }}</a></td><td>{{ o.product_name or '—' }}</td><td>{{ o.amount }}</td><td><span class='pill {{ st[1] }}'>{{ st[0] }}</span></td></tr>{% endfor %}</table></div>{% else %}<p class='muted'>هنوز سفارشی ثبت نشده است.</p>{% endif %}</div><div class='card'><h2>وضعیت سرورها</h2>{% if servers %}<table class='table'><thead><tr><th>سرور</th><th>نوع</th><th>وضعیت</th></tr></thead><tbody>{% for sv in servers %}<tr><td>{{ sv.name }}</td><td><span class='pill'>{{ {'xui':'3x-ui','pasarguard':'پاسارگارد'}[sv.type] if sv.type in ['xui','pasarguard'] else sv.type }}</span></td><td>{% if sv.alive is none %}<span class='pill'>غیرفعال</span>{% elif sv.alive %}<span class='pill ok'>متصل</span>{% else %}<span class='pill bad'>قطع</span>{% endif %}</td></tr>{% endfor %}</tbody></table>{% else %}<p class='muted'>هنوز پنلی اضافه نشده است.</p>{% endif %}</div>""").render(stats=stats, sales=sales, sales_max=sales_max, sales_week_total=sales_week_total, servers=servers, recent_orders=recent_orders, status_labels=status_labels); title="نمای کلی"
    return body, title


@app.get("/admin", response_class=HTMLResponse)
async def web_admin(request: Request):
    if not web_guard(request):
        return web_login_page()
    section = request.query_params.get("section", "dashboard")
    if section == "backups":
        return RedirectResponse("/admin/backups", status_code=303)
    sales = sales_last_days()
    sales_max = max((d["total"] for d in sales), default=0)
    sales_week_total = sum(d["total"] for d in sales)
    servers = await panel_server_status_async()
    connection = get_db()
    try:
        result = await _render_admin_section(
            section, request, connection, sales, sales_max, sales_week_total, servers
        )
    finally:
        connection.close()
    if isinstance(result, Response):
        return result
    body, title = result
    return web_render(section, title, body, request)

@app.post("/admin/login")
async def web_login(request: Request):
    form=await request.form(); password=str(form.get("password") or "")
    expected=os.getenv("WEB_ADMIN_PASSWORD", "")
    client_ip = _client_ip(request)
    if _login_blocked(client_ip):
        return web_login_page(f"تلاش‌های ناموفق زیاد بوده است؛ {LOGIN_LOCKOUT_SECONDS // 60} دقیقه دیگر دوباره امتحان کن.")
    if expected and secrets.compare_digest(password, expected):
        _LOGIN_ATTEMPTS.pop(client_ip, None)
        token=secrets.token_urlsafe(32)
        csrf_token=secrets.token_urlsafe(24)
        WEB_SESSIONS[token]={"expires": time.time()+WEB_SESSION_TTL, "csrf": csrf_token}
        response=RedirectResponse("/admin",status_code=303)
        response.set_cookie(
            WEB_SESSION_COOKIE,
            token,
            httponly=True,
            samesite="strict",
            secure=_is_https_request(request),
            max_age=WEB_SESSION_TTL,
        )
        return response
    if expected:
        _record_failed_login(client_ip)
    return web_login_page("رمز نادرست است یا WEB_ADMIN_PASSWORD تنظیم نشده.")

# One form for both panel types. The fields that depend on the type are
# toggled client-side, and validated again on the server.
PANEL_FORM_HTML = """<div class='card'><h2>افزودن پنل</h2><form method='post' class='form-grid'>
<div class='field'><label>نوع پنل</label><select name='panel_type' id='panel_type'><option value='xui'>3x-ui</option><option value='pasarguard'>PasarGuard</option></select></div>
<div class='field'><label>نام پنل</label><input name='name' required placeholder='مثلاً آلمان ۱'></div>
<div class='field'><label>آدرس پنل</label><input name='base_url' placeholder='https://panel.example.com' required><div class='hint' data-for='pasarguard' hidden>آدرس داشبورد PasarGuard، همراه با پورت؛ مثل https://panel.example.com:2087</div></div>
<div class='field'><label>لینک Subscription نمونه</label><input name='subscription_url' placeholder='https://sub.example.com/sub/{sub_id}'><div class='hint' data-for='xui'>یک لینک ساب از همین پنل کپی کن؛ ربات بقیه را می‌سازد. می‌توانی از {sub_id} در قالب استفاده کنی.</div></div>
<div class='field'><label>API Key</label><input name='api_token' type='password' required><div class='hint' data-for='xui'>توکن API از تنظیمات پنل 3x-ui.</div><div class='hint' data-for='pasarguard' hidden>کلیدی که با pg_key_ شروع می‌شود، از بخش API Keys در تنظیمات PasarGuard.</div></div>
<div class='form-actions'><button class='btn'>ذخیره پنل</button><a href='/admin?section=panels' class='btn secondary'>انصراف</a></div></form></div>
<script>(function(){var sel=document.getElementById('panel_type');function sync(){var t=sel.value;document.querySelectorAll('[data-for]').forEach(function(el){var on=el.getAttribute('data-for')===t;el.hidden=!on;el.querySelectorAll('input').forEach(function(i){i.disabled=!on})})}sel.addEventListener('change',sync);sync()})();</script>"""


@app.post("/admin/channels/global")
async def web_channels_global(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    enabled = "1" if str(form.get("enabled") or "") in ("1", "true", "on", "yes") else "0"
    set_bot_setting(MEMBERSHIP_ENABLED_KEY, enabled)
    raw_ttl = str(form.get("cache_ttl") or "").strip()
    if raw_ttl:
        try:
            ttl = max(15, min(120, int(raw_ttl)))
            set_bot_setting(MEMBERSHIP_CACHE_TTL_KEY, str(ttl))
        except ValueError:
            pass
    membership_cache.clear()
    _sync_required_channel_legacy_var()
    msg = tr("join_global_on") if enabled == "1" else tr("join_global_off")
    return RedirectResponse(f"/admin?section=channels&flash={quote(msg)}", status_code=303)


@app.post("/admin/channels/add")
async def web_channels_add(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    ch_type = str(form.get("channel_type") or "public").strip().lower()
    raw_chat_id = str(form.get("chat_id") or "").strip()
    raw_title = str(form.get("title") or "").strip()
    raw_invite = str(form.get("invite_link") or "").strip()
    try:
        sort_order = max(0, int(str(form.get("sort_order") or "100").strip()))
    except ValueError:
        sort_order = 100

    ch_input = normalize_channel_input(
        raw_chat_id,
        raw_title=raw_title,
        raw_invite_link=raw_invite,
        raw_is_private=(ch_type == "private"),
    )

    def _render_err(msg: str):
        return RedirectResponse(f"/admin?section=channels&flash={quote(msg)}", status_code=303)

    err_key = validate_channel_input(ch_input)
    if err_key:
        return _render_err(tr(err_key))

    if bot is None:
        return _render_err("ربات تلگرام در این حالت فعال نیست؛ بررسی ادمین‌بودن ربات ممکن نیست.")

    verification = await verify_bot_is_channel_admin(bot, ch_input)
    if not verification.ok:
        detail = f" ({verification.error_detail})" if verification.error_detail else ""
        return _render_err(tr(verification.error_key or "join_err_bot_not_admin") + detail)

    added_id = membership_mod.add_required_channel(
        get_db,
        now_text,
        chat_id=verification.chat_id,
        title=verification.title,
        invite_link=verification.invite_link,
        is_private=verification.is_private,
        active=True,
        sort_order=sort_order,
    )
    if added_id is None:
        return _render_err("این کانال قبلاً در لیست ثبت شده است.")

    membership_cache.clear()
    _sync_required_channel_legacy_var()
    return RedirectResponse(
        f"/admin?section=channels&flash={quote(tr('join_added_ok', title=verification.title))}",
        status_code=303,
    )


@app.post("/admin/channels/{channel_id}/toggle")
async def web_channels_toggle(channel_id: int, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    new_state = membership_mod.toggle_required_channel(get_db, now_text, channel_id)
    if new_state is None:
        return RedirectResponse(f"/admin?section=channels&flash={quote('کانال پیدا نشد.')}", status_code=303)
    membership_cache.clear()
    _sync_required_channel_legacy_var()
    msg = tr("join_toggled_on") if new_state else tr("join_toggled_off")
    return RedirectResponse(f"/admin?section=channels&flash={quote(msg)}", status_code=303)


@app.post("/admin/channels/{channel_id}/delete")
async def web_channels_delete(channel_id: int, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    membership_mod.delete_required_channel(get_db, channel_id)
    membership_cache.clear()
    _sync_required_channel_legacy_var()
    return RedirectResponse(f"/admin?section=channels&flash={quote(tr('join_deleted_ok'))}", status_code=303)


@app.post("/admin/discounts/create")
async def web_discounts_create(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    mode = str(form.get("mode") or "single").strip().lower()
    discount_type = str(form.get("discount_type") or "percent").strip().lower()
    raw_val = str(form.get("discount_value") or "").strip().translate(discounts_mod._FA_DIGITS)
    try:
        discount_value = float(raw_val)
    except ValueError:
        return RedirectResponse(f"/admin?section=discounts&flash={quote('مقدار تخفیف نامعتبر است.')}", status_code=303)

    raw_max = str(form.get("max_discount_amount") or "").strip().translate(discounts_mod._FA_DIGITS)
    max_discount = None
    if raw_max:
        try:
            max_discount = float(raw_max)
        except ValueError:
            pass

    raw_min = str(form.get("min_order_amount") or "0").strip().translate(discounts_mod._FA_DIGITS)
    try:
        min_order = max(0.0, float(raw_min))
    except ValueError:
        min_order = 0.0

    raw_total = str(form.get("usage_limit_total") or "").strip().translate(discounts_mod._FA_DIGITS)
    total_limit = int(raw_total) if raw_total.isdigit() and int(raw_total) > 0 else None

    raw_per_user = str(form.get("usage_limit_per_user") or "").strip().translate(discounts_mod._FA_DIGITS)
    per_user = int(raw_per_user) if raw_per_user.isdigit() and int(raw_per_user) > 0 else None

    try:
        starts_at = discounts_mod.parse_datetime_input(str(form.get("starts_at") or ""), end_of_day=False)
        expires_at = discounts_mod.parse_datetime_input(str(form.get("expires_at") or ""), end_of_day=True)
    except ValueError as exc:
        return RedirectResponse(f"/admin?section=discounts&flash={quote(str(exc))}", status_code=303)

    if starts_at and expires_at and expires_at <= starts_at:
        return RedirectResponse(f"/admin?section=discounts&flash={quote('تاریخ انقضا باید بعد از تاریخ شروع باشد.')}", status_code=303)

    allowed_ids = [int(str(x)) for x in (form.getlist("allowed_product_ids") if hasattr(form, "getlist") else []) if str(x).isdigit()]
    new_users_only = str(form.get("new_users_only") or "") in ("1", "true", "on", "yes")
    active = str(form.get("active") or "") in ("1", "true", "on", "yes")
    note = str(form.get("note") or "").strip()

    if mode == "batch":
        raw_cnt = str(form.get("batch_count") or "10").strip().translate(discounts_mod._FA_DIGITS)
        cnt = int(raw_cnt) if raw_cnt.isdigit() else 10
        prefix = str(form.get("prefix") or "").strip()
        created, err = discounts_mod.create_discount_codes_batch(
            get_db,
            now_text,
            count=cnt,
            prefix=prefix,
            discount_type=discount_type,
            discount_value=discount_value,
            max_discount_amount=max_discount,
            starts_at=starts_at,
            expires_at=expires_at,
            usage_limit_total=total_limit if total_limit is not None else 1,
            usage_limit_per_user=per_user if per_user is not None else 1,
            min_order_amount=min_order,
            allowed_product_ids=allowed_ids,
            new_users_only=new_users_only,
            active=active,
            note=note,
        )
        if err:
            return RedirectResponse(f"/admin?section=discounts&flash={quote(err)}", status_code=303)
        return RedirectResponse(
            f"/admin?section=discounts&flash={quote(f'✅ {len(created)} کد تخفیف دسته‌ای ساخته شد.')}",
            status_code=303,
        )

    raw_code = str(form.get("code") or "").strip()
    if not raw_code:
        raw_code = discounts_mod.generate_random_code(prefix="", length=8)
    _, err = discounts_mod.create_discount_code(
        get_db,
        now_text,
        code=raw_code,
        discount_type=discount_type,
        discount_value=discount_value,
        max_discount_amount=max_discount,
        starts_at=starts_at,
        expires_at=expires_at,
        usage_limit_total=total_limit,
        usage_limit_per_user=per_user,
        min_order_amount=min_order,
        allowed_product_ids=allowed_ids,
        new_users_only=new_users_only,
        active=active,
        note=note,
    )
    if err:
        return RedirectResponse(f"/admin?section=discounts&flash={quote(err)}", status_code=303)
    return RedirectResponse(
        f"/admin?section=discounts&flash={quote('✅ کد تخفیف با موفقیت ساخته شد.')}",
        status_code=303,
    )


@app.post("/admin/discounts/{code_id}/toggle")
async def web_discounts_toggle(code_id: int, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    new_state = discounts_mod.toggle_discount_code(get_db, now_text, code_id)
    if new_state is None:
        return RedirectResponse(f"/admin?section=discounts&flash={quote('کد تخفیف پیدا نشد.')}", status_code=303)
    msg = "✅ کد تخفیف فعال شد." if new_state else "⏸ کد تخفیف غیرفعال شد."
    return RedirectResponse(f"/admin?section=discounts&flash={quote(msg)}", status_code=303)


@app.post("/admin/discounts/{code_id}/delete")
async def web_discounts_delete(code_id: int, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    _, msg = discounts_mod.delete_discount_code(get_db, code_id)
    return RedirectResponse(f"/admin?section=discounts&flash={quote(msg)}", status_code=303)


@app.get("/admin/discounts/export")
async def web_discounts_export(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    filter_status = (request.query_params.get("status") or "all").strip().lower()
    search_q = (request.query_params.get("q") or "").strip()[:60]
    csv_bytes = discounts_mod.export_discount_codes_csv(
        get_db,
        filter_status=filter_status,
        search=search_q,
    )
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="discount-codes.csv"'},
    )


_USAGE_CARD_MAX_LOGO_BYTES = 2 * 1024 * 1024
_USAGE_CARD_LOGO_MIME = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
}


def _usage_card_logo_dir() -> Path:
    return Path(DATABASE_FILE).resolve().parent


def _delete_custom_usage_card_logos(logo_dir: Path) -> None:
    for ext in usage_card_mod.CUSTOM_LOGO_SUFFIXES:
        p = logo_dir / f"{usage_card_mod.CUSTOM_LOGO_STEM}{ext}"
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass


@app.post("/admin/usage-card/save")
async def web_usage_card_save(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    enabled = "0" if str(form.get("enabled") or "1") == "0" else "1"
    notice_text = str(form.get("notice_text") or "").strip()[:90]
    brand_val = str(form.get("brand_name") or "").strip()[:48]
    show_logo = "0" if str(form.get("show_logo") or "1") == "0" else "1"
    show_lang = "1" if str(form.get("show_lang_chip") or "0") == "1" else "0"
    digits = "en" if str(form.get("digits") or "fa").lower() == "en" else "fa"
    calendar = "gregorian" if str(form.get("calendar") or "jalali").lower() == "gregorian" else "jalali"
    accent = str(form.get("accent_color") or "").strip()[:7]
    if accent and not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        accent = ""

    set_bot_setting("usage_card_enabled", enabled)
    set_bot_setting("usage_card_notice_text", notice_text)
    set_bot_setting("usage_card_brand_name", brand_val)
    set_bot_setting("usage_card_show_logo", show_logo)
    set_bot_setting("usage_card_show_lang_chip", show_lang)
    set_bot_setting("usage_card_digits", digits)
    set_bot_setting("usage_card_calendar", calendar)
    set_bot_setting("usage_card_accent_color", accent)

    flash_msg = "✅ تنظیمات کارت مصرف ذخیره شد."
    logo_upload = form.get("logo_file")
    if logo_upload is not None and hasattr(logo_upload, "read") and getattr(logo_upload, "filename", ""):
        raw = await logo_upload.read(_USAGE_CARD_MAX_LOGO_BYTES + 1)
        if not raw:
            flash_msg = "⚠️ تنظیمات ذخیره شد اما فایل لوگو خالی بود."
        elif len(raw) > _USAGE_CARD_MAX_LOGO_BYTES:
            flash_msg = "⚠️ تنظیمات ذخیره شد اما حجم فایل لوگو بیشتر از ۲ مگابایت است."
        else:
            try:
                from PIL import Image as _PILImage
                with _PILImage.open(BytesIO(raw)) as im:
                    im.verify()
                with _PILImage.open(BytesIO(raw)) as im:
                    img_fmt = (im.format or "").upper()
                ext_map = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}
                if img_fmt not in ext_map:
                    raise ValueError("unsupported image format")
                logo_dir = _usage_card_logo_dir()
                logo_dir.mkdir(parents=True, exist_ok=True)
                _delete_custom_usage_card_logos(logo_dir)
                dest = logo_dir / f"{usage_card_mod.CUSTOM_LOGO_STEM}{ext_map[img_fmt]}"
                dest.write_bytes(raw)
                flash_msg = "✅ تنظیمات و لوگوی جدید کارت مصرف ذخیره شد."
            except Exception:
                logger.warning("Rejected invalid usage card logo upload", exc_info=True)
                flash_msg = "⚠️ تنظیمات ذخیره شد اما فایل لوگو معتبر نبود (فقط PNG، JPG یا WebP مجاز است)."

    set_bot_setting("usage_card_version", str(int(time.time() * 1000)))
    clear_vpn_name_cache()
    usage_card_mod.clear_usage_card_cache()
    return RedirectResponse(
        f"/admin?section=usage_card&flash={quote(flash_msg)}",
        status_code=303,
    )


@app.post("/admin/usage-card/logo/delete")
async def web_usage_card_logo_delete(request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    _delete_custom_usage_card_logos(_usage_card_logo_dir())
    set_bot_setting("usage_card_version", str(int(time.time() * 1000)))
    usage_card_mod.clear_usage_card_cache()
    return RedirectResponse(
        f"/admin?section=usage_card&flash={quote('✅ لوگوی اختصاصی حذف شد و به لوگوی پیش‌فرض برگشت.')}",
        status_code=303,
    )


@app.get("/admin/usage-card/logo")
async def web_usage_card_logo(request: Request):
    if not web_guard(request):
        return Response(status_code=403)
    custom = usage_card_mod.find_custom_logo_path(_usage_card_logo_dir())
    if custom is None:
        return Response(status_code=404)
    data = custom.read_bytes()
    etag = f'"{int(custom.stat().st_mtime_ns)}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304)
    try:
        from PIL import Image as _PILImage
        with _PILImage.open(BytesIO(data)) as im:
            media_type = _USAGE_CARD_LOGO_MIME.get((im.format or "").upper(), "application/octet-stream")
    except Exception:
        return Response(status_code=404)
    return Response(
        content=data,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=3600", "ETag": etag},
    )


@app.get("/admin/usage-card/preview.png")
async def web_usage_card_preview(request: Request):
    if not web_guard(request):
        return Response(status_code=403)
    qp = request.query_params
    base_settings, settings_ver = usage_card_mod.load_card_settings_from_db(get_bot_setting)
    detected_brand, _ = await detect_panel_vpn_name()
    configured_brand = (get_bot_setting(BRAND_SETTING, "") or "").strip()[:BRAND_MAX_LENGTH].strip()
    fallback_brand = detected_brand or (configured_brand if configured_brand and configured_brand != BRAND_DEFAULT else "")
    q_notice = qp.get("notice_text")
    q_brand = qp.get("brand_name")
    q_digits = qp.get("digits")
    q_cal = qp.get("calendar")
    q_accent = qp.get("accent_color")
    eff_digits = q_digits if q_digits in ("fa", "en") else base_settings.digits
    if q_brand is not None:
        preview_brand = q_brand.strip()[:48] or fallback_brand
    else:
        preview_brand = base_settings.brand_name if base_settings.brand_is_explicit else fallback_brand
    preview_settings = usage_card_mod.CardSettings(
        enabled=True,
        notice_text=(q_notice if q_notice is not None else base_settings.notice_text)[:90],
        brand_name=preview_brand,
        brand_is_explicit=bool(q_brand and q_brand.strip()) if q_brand is not None else base_settings.brand_is_explicit,
        show_logo=(qp.get("show_logo") != "0") if "show_logo" in qp else base_settings.show_logo,
        show_lang_chip=(qp.get("show_lang_chip") == "1") if "show_lang_chip" in qp else base_settings.show_lang_chip,
        digits=eff_digits,
        calendar=(q_cal if q_cal in ("jalali", "gregorian") else base_settings.calendar),
        accent_color=(q_accent if q_accent is not None else base_settings.accent_color)[:7],
        lang_code="FA" if eff_digits != "en" else "EN",
        logo_path=base_settings.logo_path,
    )
    sample_now = int(time.time() * 1000)
    gb = 1024 ** 3
    sample_data = usage_card_mod.UsageCardData(
        config_id="preview",
        username="کاربر نمونه",
        used_bytes=12.4 * gb,
        total_bytes=50.0 * gb,
        expiry_ms=sample_now + 24 * 86_400_000,
        status="active",
        service_name="اشتراک ۵۰ گیگ ماهانه",
        now_ms=sample_now,
    )
    img_bytes, fmt, _ = await usage_card_mod.render_usage_card_async(
        sample_data,
        settings=preview_settings,
        settings_version=f"prev-{settings_ver}",
        ttl_seconds=15.0,
    )
    media_type = "image/jpeg" if fmt == "jpeg" else "image/png"
    return Response(content=img_bytes, media_type=media_type)


@app.get("/admin/panel/new", response_class=HTMLResponse)
def web_panel_new(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    return web_render("panels", "افزودن پنل", PANEL_FORM_HTML, request)

@app.post("/admin/panel/new")
async def web_panel_create(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form=await request.form(); name=str(form.get("name") or "").strip(); base_url=normalize_xui_base_url(str(form.get("base_url") or "").strip()); subscription_url=str(form.get("subscription_url") or "").strip(); api_token=str(form.get("api_token") or "").strip(); panel_type=str(form.get("panel_type") or "xui").strip().lower()
    error = None
    if panel_type not in PANEL_TYPES: error = "نوع پنل معتبر نیست."
    elif not name or not base_url or not api_token: error = "نام، آدرس و API Key الزامی هستند."
    elif panel_type == "xui" and not subscription_url: error = "برای پنل 3x-ui لینک Subscription نمونه الزامی است."
    elif panel_type == "xui" and not subscription_url.startswith(("http://", "https://")): error = "لینک Subscription باید با http:// یا https:// شروع شود."
    if error: return web_render("panels", "افزودن پنل", f"<div class='card'><p>{error}</p><a class='btn secondary' href='/admin/panel/new'>بازگشت</a></div>", request)
    try:
        create_xui_panel(name, base_url, api_token, subscription_url or None, panel_type=panel_type)
    except sqlite3.IntegrityError:
        return web_render("panels", "افزودن پنل", "<div class='card'>پنلی با این نام قبلاً ثبت شده است.</div>", request)
    clear_vpn_name_cache(); usage_card_mod.clear_usage_card_cache()
    return RedirectResponse("/admin?section=panels",status_code=303)

@app.get("/admin/panel/{panel_id}/edit", response_class=HTMLResponse)
async def web_panel_edit(panel_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db(); panel=con.execute("select id,name,base_url,subscription_url,active,panel_type from xui_panels where id=?", (panel_id,)).fetchone(); con.close()
    if not panel: return web_render("panels", "پنل پیدا نشد", "<div class='card'>پنل وجود ندارد.</div>", request)
    body=_JINJA.from_string("""<div class='card'><h2>ویرایش پنل</h2><p class='muted'>API Token برای امنیت قابل مشاهده نیست؛ اگر خالی بماند، همان مقدار قبلی حفظ می‌شود.</p><form method='post' class='form-grid'><div class='field'><label>نام پنل</label><input name='name' value='{{p['name']}}' required></div><div class='field'><label>آدرس پنل</label><input name='base_url' value='{{p['base_url']}}' required></div><div class='field'><label>لینک Subscription نمونه {% if p['panel_type'] == 'pasarguard' %}(اختیاری){% endif %}</label><input name='subscription_url' value='{{p['subscription_url'] or ''}}' {% if p['panel_type'] != 'pasarguard' %}required{% endif %}><div class='hint'>یک لینک ساب از همین پنل کپی کن؛ می‌توانی از {sub_id} در قالب استفاده کنی.</div></div><div class='field'><label>API Token جدید (اختیاری)</label><input name='api_token' type='password' placeholder='بدون تغییر'></div><div class='field'><label>وضعیت</label><select name='active'><option value='1' {% if p['active'] %}selected{% endif %}>فعال</option><option value='0' {% if not p['active'] %}selected{% endif %}>غیرفعال</option></select></div><div class='form-actions'><button class='btn'>ذخیره تغییرات</button><a href='/admin?section=panels' class='btn secondary'>انصراف</a></div></form></div>""").render(p=panel)
    return web_render("panels", "ویرایش پنل", body, request)

@app.post("/admin/panel/{panel_id}/edit")
async def web_panel_edit_save(panel_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form=await request.form(); name=str(form.get("name") or "").strip(); base_url=str(form.get("base_url") or "").strip(); sub=str(form.get("subscription_url") or "").strip(); token=str(form.get("api_token") or ""); active=1 if str(form.get("active")) == "1" else 0
    con=get_db(); ptype = panel_type_of(con.execute("select panel_type from xui_panels where id=?", (panel_id,)).fetchone() or {})
    if not name or not base_url: con.close(); return web_render("panels", "ویرایش پنل", "<div class='card'>نام و آدرس الزامی است.</div>", request)
    if ptype != "pasarguard" and not sub: con.close(); return web_render("panels", "ویرایش پنل", "<div class='card'>برای پنل 3x-ui لینک Subscription الزامی است.</div>", request)
    sub = sub or None
    if token: con.execute("update xui_panels set name=?,base_url=?,subscription_url=?,api_token=?,active=? where id=?", (name,normalize_xui_base_url(base_url),sub,token,active,panel_id))
    else: con.execute("update xui_panels set name=?,base_url=?,subscription_url=?,active=? where id=?", (name,normalize_xui_base_url(base_url),sub,active,panel_id))
    con.commit(); con.close(); clear_vpn_name_cache(); usage_card_mod.clear_usage_card_cache(); return RedirectResponse("/admin?section=panels", status_code=303)

@app.get("/admin/panel/{panel_id}", response_class=HTMLResponse)
async def web_panel_detail(panel_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db(); panel=con.execute("select * from xui_panels where id=?",(panel_id,)).fetchone(); cats=con.execute("select * from categories where panel_id=? order by id",(panel_id,)).fetchall(); con.close()
    if not panel: return web_render("panels","پنل پیدا نشد","<div class='card'>پنل وجود ندارد.</div>",request)
    category_rows = []
    for category in cats:
        category_rows.append({"row": category, "inbound_ids": ", ".join(map(str, category_inbound_ids(category))) or "—"})
    body=_JINJA.from_string("""<div class='card'><h2>{{p['name']}}</h2><p class='muted'>آدرس: {{p['base_url']}}</p><p style='font-size:13px;margin:0 0 16px'>لینک Subscription: {% if p['subscription_url'] %}<span class='badge'>ثبت شده</span>{% else %}<span class='badge off'>ثبت نشده</span>{% endif %}</p><div class='actions'><a class='btn' href='/admin/panel/{{p['id']}}/category/new'>＋ افزودن دسته و تنظیم inbound</a><form method='post' action='/admin/panel/{{p['id']}}/test'><button class='btn secondary'>تست اتصال</button></form><form method='post' action='/admin/panel/{{p['id']}}/delete' data-confirm-delete="اطلاعات این پنل حذف می‌شود. ادامه می‌دهید؟" data-confirm-title="حذف پنل"><button class='btn danger'>حذف پنل</button></form></div></div><div class='card'><h2>Inbound / دسته‌بندی‌ها</h2>{% if cats %}<div class='table-wrap'><table><tr><th>نام</th><th>Inbound IDها</th><th>وضعیت</th><th>عملیات</th></tr>{% for item in cats %}{% set c=item['row'] %}<tr><td>{{c['name']}}</td><td>{{item['inbound_ids']}}</td><td>{% if c['active'] %}<span class='badge'>فعال</span>{% else %}<span class='badge off'>غیرفعال</span>{% endif %}</td><td><div class='actions'>{% if c['active'] %}<a class='btn secondary' href='/admin/category/{{c['id']}}/edit'>ویرایش inbound</a><form method='post' action='/admin/category/{{c['id']}}/delete' data-confirm-delete="این دسته و اتصال محلی آن حذف می‌شود. ادامه می‌دهید؟" data-confirm-title="حذف دسته"><button class='btn danger'>حذف</button></form>{% endif %}</div></td></tr>{% endfor %}</table></div>{% else %}<div class='empty'><div class='ic'>📁</div>دسته‌ای برای این پنل ثبت نشده است.</div>{% endif %}</div>""").render(p=panel,cats=category_rows)
    return web_render("panels", "مدیریت پنل", body, request)

@app.get("/admin/category/new", response_class=HTMLResponse)
async def web_category_new_generic(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con = get_db(); panels = con.execute("select id,name from xui_panels where active=1 order by name").fetchall(); con.close()
    options = "".join(f"<option value='{p['id']}'>{html.escape(p['name'])}</option>" for p in panels)
    body = f"""<div class='card'><h2>افزودن دسته و انتخاب Inbound</h2><p class='muted'>این بخش زیرساختی است؛ محصول از بخش «ساخت و مدیریت Config» ساخته می‌شود.</p><form method='post' class='form-grid'><div class='field'><label>نام دسته‌بندی</label><input name='name' required></div><div class='field'><label>پنل فعال</label><select name='panel_id' required>{options}</select></div><div class='field'><label>Inbound IDها</label><input name='inbound_ids' required placeholder='مثلاً 1,2'></div><div class='form-actions'><button class='btn'>ذخیره دسته‌بندی</button><a href='/admin?section=panels' class='btn secondary'>انصراف</a></div></form></div>"""
    return web_render("panels", "افزودن دسته‌بندی", body, request)

@app.post("/admin/category/new")
async def web_category_new_generic_save(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form = await request.form(); name = str(form.get("name") or "").strip()
    try: panel_id = int(form.get("panel_id")); inbound_ids = [int(x) for x in str(form.get("inbound_ids") or "").split(",") if x.strip()]
    except (TypeError, ValueError): panel_id, inbound_ids = 0, []
    if create_category(name, panel_id, inbound_ids) is None: return web_render("panels", "افزودن دسته‌بندی", "<div class='card'>داده‌ها معتبر نیستند؛ پنل فعال و حداقل یک inbound لازم است.</div>", request)
    return RedirectResponse("/admin?section=panels", status_code=303)

@app.get("/admin/panel/{panel_id}/category/new", response_class=HTMLResponse)
async def web_category_new(panel_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con = get_db(); panel = con.execute("select id,name from xui_panels where id=? and active=1", (panel_id,)).fetchone(); con.close()
    if not panel: return web_render("panels", "پنل پیدا نشد", "<div class='card'>پنل فعال وجود ندارد.</div>", request)
    body = """<div class='card'><h2>افزودن دسته‌بندی و انتخاب inbound</h2><p class='muted'>نام دسته را وارد کن؛ inboundهای واقعی پنل از دکمه دریافت می‌شوند.</p><form method='post' class='form-grid'><div class='field'><label>نام دسته‌بندی</label><input name='name' required placeholder='مثلاً VIP ایران'></div><div class='field'><label>Inboundهای فعال پنل</label><div id='inbounds' class='muted'>برای دریافت inbound روی دکمه بزن.</div><button type='button' class='btn secondary' id='load-inbounds'>دریافت inboundهای پنل</button></div><input type='hidden' name='inbound_ids' id='inbound_ids'><div class='form-actions'><button class='btn'>ذخیره دسته‌بندی</button><a href='/admin/panel/%s' class='btn secondary'>انصراف</a></div></form></div><script>(function(){var btn=document.getElementById('load-inbounds'),box=document.getElementById('inbounds'),hidden=document.getElementById('inbound_ids');btn.onclick=async function(){btn.disabled=true;try{var r=await fetch('/admin/panel/%s/inbounds');var d=await r.json();if(!d.ok){box.textContent=d.message;return}box.textContent='';(d.items||[]).forEach(function(x){var lbl=document.createElement('label');lbl.style.display='block';lbl.style.margin='8px 0';var cb=document.createElement('input');cb.type='checkbox';cb.value=String(x.id);cb.onchange=function(){hidden.value=Array.from(box.querySelectorAll('input:checked')).map(function(el){return el.value}).join(',')};lbl.appendChild(cb);lbl.appendChild(document.createTextNode(' '+String(x.id)+' | '+String(x.remark||'')+' | '+String(x.protocol||'')+':'+String(x.port||'')));box.appendChild(lbl)})}finally{btn.disabled=false}}})();</script>""" % (panel_id, panel_id)
    return web_render("panels", "افزودن دسته‌بندی", body, request)

@app.get("/admin/panel/{panel_id}/inbounds")
async def web_panel_inbounds(panel_id: int, request: Request):
    if not web_guard(request): return {"ok": False, "message": "احراز هویت لازم است."}
    panel = get_xui_panel(panel_id)
    if not panel: return {"ok": False, "message": "پنل پیدا نشد."}
    try:
        items = await panel_client(panel).list_inbounds()
    except XUIError as error:
        detail = str(error).strip() or "دریافت inboundهای پنل ناموفق بود."
        return {"ok": False, "message": detail}
    except Exception as error:
        print("خطا در دریافت inboundها:", error, flush=True)
        return {"ok": False, "message": "اتصال به پنل برقرار نشد؛ آدرس و API Key را در ویرایش پنل چک کن."}
    return {"ok": True, "items": items}

@app.post("/admin/panel/{panel_id}/category/new")
async def web_category_create(panel_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form = await request.form(); name = str(form.get("name") or "").strip()
    try: inbound_ids = [int(x) for x in str(form.get("inbound_ids") or "").split(",") if x.strip()]
    except ValueError: inbound_ids = []
    if create_category(name, panel_id, inbound_ids) is None:
        return web_render("panels", "افزودن دسته‌بندی", "<div class='card'>نام، پنل فعال و حداقل یک inbound معتبر الزامی است.</div>", request)
    return RedirectResponse(f"/admin/panel/{panel_id}", status_code=303)

@app.get("/admin/category/{category_id}/edit", response_class=HTMLResponse)
async def web_category_edit(category_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    category = get_category_with_panel(category_id)
    if not category: return web_render("panels", "دسته پیدا نشد", "<div class='card'>دسته فعال پیدا نشد.</div>", request)
    ids = ",".join(map(str, category_inbound_ids(category)))
    body = """<div class='card'><h2>ویرایش دسته‌بندی</h2><form method='post' class='form-grid'><div class='field'><label>نام دسته‌بندی</label><input name='name' value='%s' required></div><div class='field'><label>Inbound IDها</label><input name='inbound_ids' value='%s' required><div class='hint'>چند شناسه را با کاما جدا کن؛ برای انتخاب دقیق از صفحه افزودن استفاده کن.</div></div><div class='form-actions'><button class='btn'>ذخیره</button><a href='/admin/panel/%s' class='btn secondary'>انصراف</a></div></form></div>""" % (html.escape(category['name'], quote=True), ids, category['panel_id'])
    return web_render("panels", "ویرایش دسته‌بندی", body, request)

@app.post("/admin/category/{category_id}/edit")
async def web_category_edit_save(category_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    category = get_category_with_panel(category_id)
    if not category: return RedirectResponse("/admin?section=panels", status_code=303)
    form = await request.form(); name = str(form.get("name") or "").strip()
    try: inbound_ids = sorted({int(x) for x in str(form.get("inbound_ids") or "").split(",") if x.strip()})
    except ValueError: inbound_ids = []
    if not name or not inbound_ids: return web_render("panels", "ویرایش دسته‌بندی", "<div class='card'>نام و حداقل یک inbound معتبر الزامی است.</div>", request)
    con = get_db(); con.execute("update categories set name=?, inbound_ids=? where id=?", (name, json.dumps(inbound_ids), category_id)); con.commit(); con.close()
    return RedirectResponse(f"/admin/panel/{category['panel_id']}", status_code=303)

@app.post("/admin/panel/{panel_id}/delete")
async def web_panel_delete_route(panel_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con = get_db()
    panel = con.execute("select id from xui_panels where id=?", (panel_id,)).fetchone()
    if panel:
        con.execute("update products set active=0, category_id=NULL where category_id in (select id from categories where panel_id=?)", (panel_id,))
        con.execute("delete from categories where panel_id=?", (panel_id,))
        con.execute("delete from xui_panels where id=?", (panel_id,))
        con.commit()
    con.close()
    clear_vpn_name_cache(); usage_card_mod.clear_usage_card_cache()
    return RedirectResponse("/admin?section=panels", status_code=303)


@app.post("/admin/category/{category_id}/delete")
async def web_category_delete(category_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    deleted, _ = delete_category(category_id)
    return RedirectResponse("/admin?section=panels", status_code=303)

@app.post("/admin/panel/{panel_id}/test")
async def web_panel_test(panel_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    panel = get_xui_panel(panel_id)
    message="پنل پیدا نشد."
    if panel:
        try:
            result=await panel_client(panel).list_inbounds(); unit="گروه" if panel_type_of(panel) == "pasarguard" else "inbound"; message=f"اتصال موفق است؛ {len(result)} {unit} دریافت شد." if result is not None else "پاسخ معتبری از پنل دریافت نشد."
        except XUIError:
            message="اتصال ناموفق بود. جزئیات حساس نمایش داده نمی‌شود."
    return web_render("panels","تست اتصال",f"<div class='card'>{message}</div>",request)

@app.post("/admin/home-layout")
async def web_home_layout_save(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    raw_rows = str(form.get("rows") or "")
    parsed_rows = []
    if raw_rows:
        for raw_row in raw_rows.split("|"):
            keys = [key for key in raw_row.split(",") if key in HOME_BUTTONS and key not in {item for row in parsed_rows for item in row}]
            if keys: parsed_rows.append(keys)
    if not parsed_rows:
        order = [key for key in str(form.get("order") or "").split(",") if key in HOME_BUTTONS]
        order += [key for key in HOME_BUTTONS if key not in order]
        parsed_rows = home_layout_rows({"order": order, "columns": form.get("columns") or 2})
    used = {key for row in parsed_rows for key in row}
    parsed_rows += [[key] for key in HOME_BUTTONS if key not in used]
    order = [key for row in parsed_rows for key in row]
    try: columns = max(1, min(int(form.get("columns") or 2), 3))
    except (TypeError, ValueError): columns = 2
    con = get_db()
    con.execute("INSERT INTO app_settings(key,value,updated_at) VALUES('home_layout',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at", (json.dumps({"rows": parsed_rows, "order": order, "columns": columns}, ensure_ascii=False), now_text()))
    con.commit(); con.close()
    global main_keyboard
    main_keyboard = get_main_keyboard()
    return RedirectResponse("/admin?section=home", status_code=303)

@app.get("/admin/users", response_class=HTMLResponse)
async def web_users_compat(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    return RedirectResponse("/admin?section=users", status_code=303)

@app.get("/admin/product/new", response_class=HTMLResponse)
async def web_product_new(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db(); categories=con.execute("select id,name,panel_id from categories where active=1 order by name").fetchall(); con.close()
    options="".join(f"<option value='{c['id']}'>{html.escape(c['name'])} (پنل {c['panel_id']})</option>" for c in categories)
    if not categories:
        # The dropdown alone would look like a bug; point at the missing step.
        body=f"""<div class='card'><h2>افزودن محصول پنلی</h2><div class='empty'><div class='ic'>🗂</div>اول یک «مدل inbound» (دسته‌بندی) بساز؛ محصول به آن وصل می‌شود و inboundها از پنل کشیده می‌شوند.</div><div class='actions'><a class='btn' href='/admin/category/new'>＋ افزودن دسته‌بندی و انتخاب Inbound</a><a class='btn secondary' href='/admin?section=panels'>رفتن به پنل‌ها</a></div></div>"""
        return web_render("products", "افزودن محصول پنلی", body, request)
    body=f"""<div class='card'><h2>افزودن محصول پنلی</h2><p class='muted'>محصول فقط به مدل inbound وصل می‌شود و موجودی دستی ندارد.</p><form method='post' class='form-grid'><div class='field'><label>نام محصول</label><input name='name' required></div><div class='field'><label>مدت (روز)</label><input name='duration_days' type='number' min='1' required></div><div class='field'><label>حجم (GB)</label><input name='volume_gb' type='number' min='0.01' step='0.01' required></div><div class='field'><label>قیمت (تومان)</label><input name='price' type='number' min='0' step='1' required></div><div class='field'><label>ترتیب نمایش (عدد کوچک‌تر = بالاتر در لیست ربات)</label><input name='sort_order' type='number' value='100' min='0' step='1'></div><div class='field'><label>مدل inbound</label><select name='category_id' required><option value=''>انتخاب کن</option>{options}</select></div><div class='form-actions'><button class='btn'>ذخیره محصول</button><a href='/admin?section=products' class='btn secondary'>انصراف</a></div></form></div>"""
    return web_render("products", "افزودن محصول پنلی", body, request)

@app.get("/admin/custom-plan/new", response_class=HTMLResponse)
async def web_custom_plan_new(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db(); categories=con.execute("select id,name,panel_id from categories where active=1 order by name").fetchall(); con.close()
    options="".join(f"<option value='{c['id']}'>{html.escape(c['name'])} (پنل {c['panel_id']})</option>" for c in categories)
    body=f"""<div class='card'><h2>افزودن کانفیگ دلخواه</h2><p class='muted'>مشتری حجم را بین حداقل و حداکثر و مدت را از ۱ روز تا حداکثر روز انتخاب می‌کند. قیمت = حجم × قیمت هر گیگ؛ تعداد روز روی قیمت اثر ندارد، فقط بیش از ۳۰ روز به ازای هر ۳۰ روزِ اضافه درصدِ تخفیف از مبلغ نهایی کم می‌شود.</p><form method='post' class='form-grid'><div class='field'><label>نام (همین در لیست خرید ربات دیده می‌شود)</label><input name='name' value='کانفیگ دلخواه' required></div><div class='field'><label>دسته / پنل</label><select name='category_id' required><option value=''>انتخاب کن</option>{options}</select></div><div class='field'><label>حداقل حجم (گیگ)</label><input name='min_volume_gb' type='number' min='0.01' step='0.01' required></div><div class='field'><label>حداکثر حجم (گیگ)</label><input name='max_volume_gb' type='number' min='0.01' step='0.01' required></div><div class='field'><label>حداکثر روز</label><input name='max_days' type='number' min='1' step='1' required><div class='hint'>حداقل مدت همیشه ۱ روز است.</div></div><div class='field'><label>قیمت هر گیگ (تومان)</label><input name='price_per_gb' type='number' min='1' step='1' required></div><div class='field'><label>درصد تخفیف به ازای هر ۳۰ روزِ اضافه (خالی = بدون تخفیف)</label><input name='discount_percent' type='number' min='0' max='100' step='0.5'></div><div class='form-actions'><button class='btn'>ذخیره کانفیگ دلخواه</button><a href='/admin?section=products' class='btn secondary'>انصراف</a></div></form></div>"""
    return web_render("products", "افزودن کانفیگ دلخواه", body, request)


@app.post("/admin/custom-plan/new")
async def web_custom_plan_create(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    try:
        create_custom_plan(**_parse_custom_plan_form(form))
    except ValueError as error:
        return web_render("products", "افزودن کانفیگ دلخواه", f"<div class='card'><p>{html.escape(str(error))}</p><a class='btn secondary' href='/admin/custom-plan/new'>بازگشت به فرم</a></div>", request)
    return RedirectResponse("/admin?section=products", status_code=303)


@app.post("/admin/product/new")
async def web_product_create(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form=await request.form()
    try:
        name=str(form.get("name") or "").strip(); days=int(form.get("duration_days")); volume=float(form.get("volume_gb")); price=float(form.get("price")); category_id=int(form.get("category_id")); sort_order=int(str(form.get("sort_order") or "100").strip())
        category=get_category_with_panel(category_id)
        if not name or days <= 0 or volume <= 0 or price < 0 or category is None or not category_inbound_ids(category): raise ValueError
    except (TypeError, ValueError):
        return web_render("products", "افزودن محصول پنلی", "<div class='card'>اطلاعات واردشده معتبر نیست یا مدل inbound انتخاب‌شده فعال نیست.</div>", request)
    if create_product(name, days, volume, price, category_id, sort_order=sort_order) is None:
        return web_render("products", "افزودن محصول پنلی", "<div class='card'>محصولی با این نام قبلاً ثبت شده است.</div>", request)
    return RedirectResponse("/admin?section=products", status_code=303)

@app.get("/admin/product/{product_id}/edit", response_class=HTMLResponse)
async def web_product_edit(product_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con = get_db()
    product = con.execute("""select p.*, c.name as category_name from products p left join categories c on c.id=p.category_id where p.id=?""", (product_id,)).fetchone()
    categories = con.execute("select id,name,panel_id from categories where active=1 order by name").fetchall()
    con.close()
    if not product:
        return web_render("products", "ویرایش", "<div class='card'>موردی پیدا نشد.</div>", request)
    options = "".join(f"<option value='{c['id']}' {'selected' if c['id'] == product['category_id'] else ''}>{html.escape(c['name'])} (پنل {c['panel_id']})</option>" for c in categories)
    name_field = f"<div class='field'><label>نام</label><input name='name' value='{html.escape(str(product['name']), quote=True)}' required></div>"
    base_fields = (
        f"<div class='field'><label>ترتیب نمایش (عدد کوچک‌تر = بالاتر در لیست ربات)</label><input name='sort_order' type='number' min='0' step='1' value='{product['sort_order'] if product['sort_order'] is not None else 100}'></div>"
        f"<div class='field'><label>مدت (روز)</label><input name='duration_days' type='number' min='1' value='{product['duration_days']}' required></div>"
        f"<div class='field'><label>حجم (GB)</label><input name='volume_gb' type='number' min='0.01' step='0.01' value='{product['volume_gb']}' required></div>"
        f"<div class='field'><label>قیمت (تومان)</label><input name='price' type='number' min='0' step='1' value='{product['price']}' required></div>"
    )
    inbound_field = f"<div class='field'><label>مدل inbound</label><select name='category_id' required>{options}</select></div>"
    if product["kind"] == "custom":
        def box(column):  # a limit the old model did not have shows as an empty box
            return product[column] if product[column] is not None else ""
        body = f"""<div class='card'><h2>ویرایش کانفیگ دلخواه</h2><form method='post' action='/admin/custom-plan/{product_id}/edit' class='form-grid'>{name_field}<div class='field'><label>دسته / پنل</label><select name='category_id' required>{options}</select></div><div class='field'><label>حداقل حجم (گیگ)</label><input name='min_volume_gb' type='number' min='0.01' step='0.01' value='{product['volume_gb']}' required></div><div class='field'><label>حداکثر حجم (گیگ)</label><input name='max_volume_gb' type='number' min='0.01' step='0.01' value='{box('max_volume_gb')}' required></div><div class='field'><label>حداکثر روز</label><input name='max_days' type='number' min='1' step='1' value='{box('max_days')}' required><div class='hint'>حداقل مدت همیشه ۱ روز است.</div></div><div class='field'><label>قیمت هر گیگ (تومان)</label><input name='price_per_gb' type='number' min='1' step='1' value='{box('price_per_gb')}' required></div><div class='field'><label>درصد تخفیف به ازای هر ۳۰ روزِ اضافه (خالی = بدون تخفیف)</label><input name='discount_percent' type='number' min='0' max='100' step='0.5' value='{product['extra_30d_discount_percent'] or ''}'></div><div class='form-actions'><button class='btn'>ذخیره تغییرات</button><a href='/admin?section=products' class='btn secondary'>انصراف</a></div></form></div>"""
        return web_render("products", "ویرایش کانفیگ دلخواه", body, request)
    body = f"""<div class='card'><h2>ویرایش Config</h2><form method='post' class='form-grid'>{name_field}{base_fields}{inbound_field}<div class='form-actions'><button class='btn'>ذخیره تغییرات</button><a href='/admin?section=products' class='btn secondary'>انصراف</a></div></form></div>"""
    return web_render("products", "ویرایش Config", body, request)


def _parse_custom_plan_form(form) -> dict:
    return dict(
        name=str(form.get("name") or ""),
        category_id=form.get("category_id") or 0,
        min_volume_gb=form.get("min_volume_gb") or 0,
        max_volume_gb=form.get("max_volume_gb") or 0,
        max_days=form.get("max_days") or 0,
        price_per_gb=form.get("price_per_gb") or 0,
        discount_percent=form.get("discount_percent") or "",
    )


@app.post("/admin/product/{product_id}/edit")
async def web_product_edit_save(product_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    try:
        name = str(form.get("name") or "").strip()
        days = int(form.get("duration_days")); volume = float(form.get("volume_gb")); price = float(form.get("price")); category_id = int(form.get("category_id")); sort_order = int(str(form.get("sort_order") or "100").strip())
        category = get_category_with_panel(category_id)
        if not name or days <= 0 or volume <= 0 or price < 0 or category is None or not category_inbound_ids(category): raise ValueError
    except (TypeError, ValueError):
        return web_render("products", "ویرایش Config", "<div class='card'>اطلاعات نامعتبر است یا مدل inbound فعال نیست.</div>", request)
    if not update_product(product_id, name, days, volume, price, category_id, sort_order=sort_order):
        return web_render("products", "ویرایش Config", "<div class='card'>ویرایش انجام نشد؛ نام تکراری یا محصول غیرفعال است.</div>", request)
    return RedirectResponse("/admin?section=products", status_code=303)


@app.post("/admin/custom-plan/{product_id}/edit")
async def web_custom_plan_edit_save(product_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    try:
        ok = update_custom_plan(product_id, **_parse_custom_plan_form(form))
    except ValueError as error:
        return web_render("products", "ویرایش کانفیگ دلخواه", f"<div class='card'><p>{html.escape(str(error))}</p><a class='btn secondary' href='/admin/product/{product_id}/edit'>بازگشت</a></div>", request)
    if not ok:
        return web_render("products", "ویرایش کانفیگ دلخواه", "<div class='card'>ویرایش انجام نشد؛ این مورد فعال نیست یا کانفیگ دلخواه نیست.</div>", request)
    return RedirectResponse("/admin?section=products", status_code=303)


@app.get("/admin/test", response_class=HTMLResponse)
async def web_test_settings(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db(); categories=con.execute("select id,name,panel_id from categories where active=1 order by name").fetchall(); con.close(); setting=get_trial_settings()
    options="".join(f"<option value='{c['id']}' {'selected' if setting and setting['category_id']==c['id'] else ''}>{html.escape(c['name'])} (پنل {c['panel_id']})</option>" for c in categories)
    current=f"{setting['duration_days']} روز / {setting['volume_gb']} GB" if setting else "تنظیم نشده"
    body=f"""<div class='card'><h2>تنظیم سرویس تست پنلی</h2><p class='muted'>وضعیت فعلی: {current}</p><form method='post' class='form-grid'><div class='field'><label>مدل inbound</label><select name='category_id' required><option value=''>انتخاب کن</option>{options}</select></div><div class='field'><label>مدت تست (روز)</label><input name='duration_days' type='number' min='1' value='{setting['duration_days'] if setting else 1}' required></div><div class='field'><label>حجم تست (GB)</label><input name='volume_gb' type='number' min='0.01' step='0.01' value='{setting['volume_gb'] if setting else 1}' required></div><div class='form-actions'><button class='btn'>ذخیره تنظیمات تست</button><a href='/admin?section=products' class='btn secondary'>انصراف</a></div></form></div>"""
    return web_render("products", "تنظیم سرویس تست", body, request)

@app.post("/admin/test")
async def web_test_settings_save(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form=await request.form()
    try:
        category_id=int(form.get("category_id")); days=int(form.get("duration_days")); volume=float(form.get("volume_gb")); category=get_category_with_panel(category_id)
        if days <= 0 or volume <= 0 or category is None or not category_inbound_ids(category): raise ValueError
    except (TypeError, ValueError):
        return web_render("products", "تنظیم سرویس تست", "<div class='card'>تنظیمات تست معتبر نیست.</div>", request)
    save_trial_settings(category_id, days, volume)
    return RedirectResponse("/admin?section=products", status_code=303)

@app.get("/admin/user/{telegram_id}", response_class=HTMLResponse)
async def web_user_detail(telegram_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db(); user=con.execute("select * from users where telegram_id=?", (telegram_id,)).fetchone(); orders=con.execute("select o.id,o.status,o.amount,o.created_at,p.name from orders o left join products p on p.id=o.product_id where o.telegram_id=? order by o.id desc limit 20", (telegram_id,)).fetchall(); con.close()
    if not user: return web_render("users", "کاربر پیدا نشد", "<div class='card'>کاربر وجود ندارد.</div>", request)
    body=_JINJA.from_string("""<div class='card'><h2>{{u['first_name'] or 'کاربر'}}</h2><p class='muted'>Telegram ID: {{u['telegram_id']}} · Username: {{u['username'] or '—'}}</p><p style='font-size:14px;margin:0 0 18px'>موجودی فعلی: <b>{{u['balance']}}</b> تومان</p><form method='post' action='/admin/user/{{u['telegram_id']}}/balance' class='form-grid' style='max-width:360px'><div class='field'><label>مقدار تغییر موجودی (مثبت یا منفی)</label><input name='amount' type='number' step='1' required placeholder='مثلاً 50000 یا -20000'></div><button class='btn'>ثبت تغییر موجودی</button></form></div><div class='card'><h2>آخرین سفارش‌ها</h2>{% if orders %}<div class='table-wrap'><table><tr><th>شناسه</th><th>محصول</th><th>مبلغ</th><th>وضعیت</th><th>تاریخ</th></tr>{% for o in orders %}<tr><td>{{o['id']}}</td><td>{{o['name'] or '—'}}</td><td>{{o['amount']}}</td><td>{{o['status']}}</td><td>{{o['created_at']}}</td></tr>{% endfor %}</table></div>{% else %}<div class='empty'><div class='ic'>📦</div>سفارشی ثبت نشده است.</div>{% endif %}</div>""").render(u=user, orders=orders)
    return web_render("users", "جزئیات کاربر", body, request)

@app.post("/admin/user/{telegram_id}/balance")
async def web_user_balance(telegram_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    try: amount=float((await request.form()).get("amount"))
    except (TypeError, ValueError): return web_render("users", "تغییر موجودی", "<div class='card'>مقدار نامعتبر است.</div>", request)
    if amount == 0:
        return web_render("users", "تغییر موجودی", "<div class='card'>مقدار تغییر موجودی باید غیرصفر باشد.</div>", request)
    res = adjust_balance(telegram_id, amount, "admin_adjust", admin_id=None, note="تغییر موجودی از وب‌پنل")
    if not res.get("success"):
        return web_render("users", "تغییر موجودی", f"<div class='card'><p>{html.escape(str(res.get('message') or 'تغییر موجودی انجام نشد.'))}</p><a class='btn secondary' href='/admin/user/{telegram_id}'>بازگشت</a></div>", request)
    return RedirectResponse(f"/admin/user/{telegram_id}", status_code=303)

async def web_panel_status(request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con = get_db()
    panels = con.execute("select id,name,base_url,active,subscription_url,api_token,panel_type from xui_panels order by id desc").fetchall()
    con.close()
    rows = []
    for panel in panels:
        try:
            snapshot = await fetch_panel_status(dict(panel))
        except Exception as error:
            print(f"panel status check failed for panel {panel['id']} ({panel['name']}): {type(error).__name__}: {error}")
            snapshot = {"reachable": False, "latency_ms": None, "api": "offline", "server_status": None, "inbounds": [], "error": "بررسی وضعیت پنل با خطای داخلی مواجه شد."}
        rows.append({"panel": panel, "status": snapshot})
    body = _JINJA.from_string("""<div class='card'><h2>وضعیت واقعی پنل‌ها</h2><p class='muted'>برای هر پنل درخواست احراز هویت‌شده به API ارسال می‌شود. نتیجه شامل سلامت API، Ping، CPU، RAM، Disk، Xray و inboundهاست.</p></div><div class='card'><div class='table-wrap'><table><tr><th>پنل</th><th>وضعیت API</th><th>Ping</th><th>سرور</th><th>Xray</th><th>Inbound</th><th>جزئیات</th></tr>{% for item in rows %}{% set s=item['status'] %}{% set server=s['server_status'] or {} %}{% set xray=server.get('xray') or {} %}<tr><td>{{item['panel']['name']}}<br><small>{{item['panel']['base_url']}}</small></td><td>{% if s['api']=='online' %}<span class='badge'>آنلاین</span>{% else %}<span class='badge off'>آفلاین</span>{% endif %}</td><td>{{s['latency_ms'] or '—'}}{% if s['latency_ms'] %} ms{% endif %}</td><td>CPU: {{server.get('cpu','—')}}<br>RAM: {{server.get('mem',{}).get('current','—')}} / {{server.get('mem',{}).get('total','—')}}<br>Disk: {{server.get('disk',{}).get('current','—')}} / {{server.get('disk',{}).get('total','—')}}</td><td>{{xray.get('state','—')}}<br>{{xray.get('version','—')}}</td><td>{{s['inbounds']|length}}</td><td>{{s['error'] or 'تأیید شد'}}</td></tr>{% else %}<tr><td colspan='7'>پنلی ثبت نشده است.</td></tr>{% endfor %}</table></div></div>""").render(rows=rows)
    return web_render("panel-status", "وضعیت واقعی پنل‌ها", body, request)


@app.get("/admin/panel-status", response_class=HTMLResponse)
async def web_panel_status_route(request: Request):
    return await web_panel_status(request)


@app.post("/admin/product/{product_id}/delete")
async def web_product_delete(product_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db()
    # free the name: uniqueness binds only live products (name_key), so the
    # admin can create a product with the same name again. The row survives:
    # historical orders still point at it.
    cur=con.execute(
        "UPDATE products SET active=0, category_id=NULL, name_key = name || '##deleted##' || id WHERE id=?",
        (product_id,),
    )
    con.commit()
    con.close()
    return RedirectResponse("/admin?section=products", status_code=303)

@app.post("/admin/product/{product_id}/sort")
async def web_product_sort(product_id: int, request: Request):
    """Quick reposition from the products table."""
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    try:
        set_product_sort_order(product_id, form.get("sort_order"))
    except ValueError as error:
        return RedirectResponse("/admin?section=products&flash=" + quote(str(error)), status_code=303)
    return RedirectResponse("/admin?section=products", status_code=303)


@app.post("/admin/product/{product_id}/disable")
async def web_product_disable(product_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db(); con.execute("update products set active=0 where id=?",(product_id,)); con.commit(); con.close(); return RedirectResponse("/admin?section=products",status_code=303)
@app.post("/admin/product/{product_id}/enable")
async def web_product_enable(product_id: int, request: Request):
    if not web_guard(request): return RedirectResponse("/admin", status_code=303)
    con=get_db(); con.execute("update products set active=1 where id=? and category_id in (select c.id from categories c join xui_panels p on p.id=c.panel_id where c.active=1 and p.active=1)", (product_id,)); con.commit(); con.close(); return RedirectResponse("/admin?section=products",status_code=303)

@app.get("/admin/toggle-theme")
def web_toggle_theme(request: Request):
    """Flip light/dark (or set an explicit ?to=); remembered per browser."""
    current = request.cookies.get("lite_theme", "light")
    target = request.query_params.get("to", "")
    next_theme = target if target in ("light", "dark") else ("dark" if current != "dark" else "light")
    back = str(request.query_params.get("back") or request.query_params.get("section") or "/admin").strip()
    if not back.startswith("/admin") or back.startswith("//") or "\\" in back or "\r" in back or "\n" in back:
        back = "/admin"  # never bounce off the panel
    response = RedirectResponse(back, status_code=303)
    response.set_cookie("lite_theme", next_theme, max_age=365 * 86400, httponly=False, samesite="strict", secure=_is_https_request(request))
    return response


@app.post("/admin/runtime/support")
async def web_runtime_support(request: Request):
    """Save the support identity shown behind the Telegram support button."""
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    support_id = str(form.get("support_id") or "").strip()
    support_username = str(form.get("support_username") or "").strip().lstrip("@")
    if support_id and not support_id.isdigit():
        return RedirectResponse("/admin?section=runtime&flash=" + quote("آیدی پشتیبان باید فقط عدد باشد."), status_code=303)
    updates = {}
    if support_id:
        updates["SUPPORT_ID"] = support_id
    if support_username:
        updates["SUPPORT_USERNAME"] = support_username
    if not updates:
        return RedirectResponse("/admin?section=runtime&flash=" + quote("چیزی برای ذخیره وارد نشده است."), status_code=303)
    try:
        update_env_file(ENV_FILE, updates)
    except (ValueError, OSError):
        return RedirectResponse("/admin?section=runtime&flash=" + quote("ذخیره‌سازی ناموفق بود."), status_code=303)
    load_dotenv(ENV_FILE, override=True)
    return RedirectResponse("/admin?section=runtime&flash=" + quote("شناسه پشتیبانی ذخیره شد."), status_code=303)


@app.post("/admin/runtime/reseller-panel")
async def web_runtime_reseller_panel(request: Request):
    """Edit the reseller-panel message shown behind the Telegram button."""
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    panel_text = str(form.get("panel_text") or "").strip()
    if not panel_text:
        return RedirectResponse("/admin?section=runtime&flash=" + quote("متن خالی است."), status_code=303)
    set_bot_setting("reseller_panel_text", panel_text)
    return RedirectResponse("/admin?section=runtime&flash=" + quote("متن پنل نمایندگی ذخیره شد."), status_code=303)


@app.post("/admin/gateways/card")
async def web_gateways_card(request: Request):
    """Edit the card-to-card receipt details."""
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    try:
        number, owner = validate_gateway_card(str(form.get("card_number") or ""), str(form.get("card_owner") or ""))
    except ValueError as error:
        return RedirectResponse("/admin?section=gateways&flash=" + quote(str(error)), status_code=303)
    try:
        update_env_file(ENV_FILE, {"CARD_NUMBER": number, "CARD_OWNER": owner})
    except OSError:
        return RedirectResponse(
            "/admin?section=gateways&flash=" + quote("ذخیره‌سازی روی این پلتفرم ممکن نیست؛ متغیرها را از تنظیمات Railway تغییر بده."),
            status_code=303,
        )
    load_dotenv(ENV_FILE, override=True)
    return RedirectResponse("/admin?section=gateways&flash=" + quote("جزئیات کارت ذخیره شد."), status_code=303)


@app.post("/admin/gateways/provider/new")
async def web_gateway_provider_new(request: Request):
    """Register a gateway; it stays disabled until toggled on."""
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    form = await request.form()
    key = str(form.get("key") or "").strip().lower()
    title = str(form.get("title") or "").strip()
    config_raw = str(form.get("config_json") or "").strip() or "{}"
    if not re.fullmatch(r"[a-z0-9_-]+", key) or not title:
        return RedirectResponse("/admin?section=gateways&flash=" + quote("کلید باید حروف/رقم/خط تیره باشد و عنوان لازم است."), status_code=303)
    try:
        config = json.loads(config_raw)
        if not isinstance(config, dict):
            raise ValueError
    except ValueError:
        return RedirectResponse("/admin?section=gateways&flash=" + quote("پیکربندی JSON معتبر نیست."), status_code=303)
    connection = get_db()
    try:
        try:
            connection.execute(
                "INSERT INTO payment_providers (key, title, enabled, config_json, created_at) VALUES (?, ?, 0, ?, ?)",
                (key, title, json.dumps(config, ensure_ascii=False), now_text()),
            )
            connection.commit()
        except sqlite3.IntegrityError:
            return RedirectResponse("/admin?section=gateways&flash=" + quote("درگاهی با این کلید از قبل هست."), status_code=303)
    finally:
        connection.close()
    return RedirectResponse("/admin?section=gateways&flash=" + quote(f"درگاه «{title}» اضافه شد (خاموش)."), status_code=303)


@app.post("/admin/gateways/provider/{provider_id}/toggle")
async def web_gateway_provider_toggle(provider_id: int, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    connection = get_db()
    try:
        connection.execute("UPDATE payment_providers SET enabled = CASE enabled WHEN 1 THEN 0 ELSE 1 END WHERE id = ?", (provider_id,))
        connection.commit()
    finally:
        connection.close()
    return RedirectResponse("/admin?section=gateways&flash=" + quote("وضعیت درگاه عوض شد."), status_code=303)


@app.post("/admin/gateways/provider/{provider_id}/delete")
async def web_gateway_provider_delete(provider_id: int, request: Request):
    if not web_guard(request):
        return RedirectResponse("/admin", status_code=303)
    connection = get_db()
    try:
        connection.execute("DELETE FROM payment_providers WHERE id = ?", (provider_id,))
        connection.commit()
    finally:
        connection.close()
    return RedirectResponse("/admin?section=gateways&flash=" + quote("درگاه حذف شد."), status_code=303)


@app.post("/admin/logout")
async def web_logout(request: Request):
    token=request.cookies.get(WEB_SESSION_COOKIE); WEB_SESSIONS.pop(token, None)
    response=RedirectResponse("/admin",status_code=303)
    response.delete_cookie(WEB_SESSION_COOKIE, secure=_is_https_request(request))
    return response

DATABASE_FILE = Path(os.getenv("DATABASE_FILE", str(BASE_DIR / "bot.db")))
if not DATABASE_FILE.is_absolute():
    DATABASE_FILE = BASE_DIR / DATABASE_FILE
# Container platforms mount a persistent volume at a path that may not
# exist yet on first boot — create it so SQLite can write there.
try:
    DATABASE_FILE.parent.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
WEB_ONLY_MODE = os.getenv("WEB_ONLY", "0") == "1"
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# Railway (and other container platforms) have no systemd/sudo, so the
# service-control helpers are unavailable there. Detect this once and let
# the web panel degrade gracefully instead of crashing.
# Railway (and other container platforms) have no systemd/sudo, so the
# service-control helpers are unavailable there. Decide by Railway's own
# variables: the base image (Debian) ships an /etc/systemd/system directory,
# so "no such directory" was true on the dev machine and false on Railway.
def _detect_container_platform() -> bool:
    if any(os.getenv(key) for key in (
        "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID",
        "RAILWAY_PUBLIC_DOMAIN", "RAILWAY_STATIC_URL",
    )):
        return True
    if os.path.exists("/.dockerenv"):
        return True
    return not os.path.exists("/etc/systemd/system") and not os.path.exists("/usr/local/sbin/litebot-admin")


IS_CONTAINER_PLATFORM = _detect_container_platform()


def is_mount_point(path, mounts_file="/proc/mounts") -> bool:
    """Is `path` itself a mount point? A Railway volume is one; the plain
    directory baked into the image is not, and is wiped on every redeploy."""
    target = str(path).rstrip("/") or "/"
    try:
        with open(mounts_file, encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) > 1 and parts[1] == target:
                    return True
    except OSError:
        pass
    return False


VOLUME_WARNING = (
    "⚠️ حافظه‌ی دائمی وصل نیست: این پنل روی Railway بدون Volume اجرا می‌شود و "
    "با هر بار دیپلوی، پنل‌ها، محصولات، کاربران و سفارش‌ها پاک می‌شوند. "
    "برای نگه‌داشتن داده‌ها در داشبورد Railway برو به Settings → Volumes → Add Volume "
    "و مسیر mount را /app/data بگذار."
)


def persistent_storage_warning(mounts_file="/proc/mounts"):
    """Text of the warning when the database will not survive a redeploy."""
    if not IS_CONTAINER_PLATFORM:
        return None
    if is_mount_point(DATABASE_FILE.parent, mounts_file=mounts_file):
        return None
    return VOLUME_WARNING

STARTUP_NOTICE_SETTING = "startup_notice_sent"


def startup_message_text(bot_username: str, panel_address: str, container: bool) -> str:
    """The 'installation succeeded' message the admins get when the bot comes up.

    On a container platform there is no terminal and no `litebot-menu`, so
    that line would only confuse; the panel is managed by the platform.
    """
    terminal_line = (
        ""
        if container
        else "🛠 پنل مدیریت ترمینال:\n<code>sudo litebot-menu</code>\n\n"
    )
    return (
        "✅ <b>نصب و راه‌اندازی با موفقیت انجام شد</b>\n\n"
        f"🤖 ربات: @{html.escape(bot_username or '')}\n"
        "📡 وضعیت ربات: <b>فعال</b>\n"
        f"🌐 آدرس وب‌پنل: <code>{html.escape(panel_address)}</code>\n\n"
        f"{terminal_line}"
        "⚙️ تنظیمات از داخل وب‌پنل قابل تغییر است."
    )


def startup_notice_already_sent() -> bool:
    return get_bot_setting(STARTUP_NOTICE_SETTING) == "1"


def mark_startup_notice_sent() -> None:
    set_bot_setting(STARTUP_NOTICE_SETTING, "1")


async def notify_admins_startup(bot_instance) -> bool:
    """Tell the admins the bot is up, with the panel address.

    A server boots rarely and each boot is worth a message (its address can
    change). A container platform restarts and redeploys on every variable
    change, so there the notice goes out only the first time; the flag lives
    in the database on the volume. Returns True when a message was sent.
    """
    if IS_CONTAINER_PLATFORM and startup_notice_already_sent():
        return False
    try:
        me = await bot_instance.get_me()
    except Exception as error:
        print("خطا در دریافت اطلاعات ربات:", error, flush=True)
        return False
    message = startup_message_text(me.username or "", detect_panel_address(), IS_CONTAINER_PLATFORM)
    sent = False
    for admin_id in admin_ids_for_notifications():
        try:
            await bot_instance.send_message(admin_id, message, parse_mode="HTML")
            sent = True
        except Exception as error:
            print("خطا در ارسال پیام نصب به ادمین:", error, flush=True)
    if sent and IS_CONTAINER_PLATFORM:
        mark_startup_notice_sent()
    return sent


BRAND_SETTING = "brand_name"
BRAND_MAX_LENGTH = 40
BRAND_DEFAULT = "ربات"


def brand_name() -> str:
    """The brand the customers read: set in the web panel, read live.

    Empty means nobody configured it, and the neutral word is used — never
    the product's own name, because this bot runs under other people's brands.
    """
    name = re.sub(r"\s+", " ", get_bot_setting(BRAND_SETTING, "")).strip()
    return name[:BRAND_MAX_LENGTH].strip() or BRAND_DEFAULT


def brand_html() -> str:
    return html.escape(brand_name())


def welcome_text(first_name: str) -> str:
    return (
        f"👋 به <b>{brand_html()}</b> خوش آمدی.\n\n"
        "اشتراک VPN رو در چند ثانیه بگیر:\n"
        "۱. روی «🛒 خرید اشتراک» بزن\n"
        "۲. روش پرداخت رو انتخاب کن\n"
        "۳. لینک اتصال همون‌جا برات ارسال می‌شه"
    )


def help_text() -> str:
    text = (
        f"ℹ️ <b>راهنمای {brand_html()}</b>\n\n"
        "🛒 <b>خرید اشتراک</b> — انتخاب محصول و پرداخت کارت‌به‌کارت یا با کیف پول\n"
        "📦 <b>اشتراک‌های من</b> — لینک اتصال و مصرف باقی‌مانده\n"
        "🎁 <b>تست رایگان</b> — یک‌بار برای هر کاربر\n"
        "👤 <b>حساب کاربری</b> — موجودی و شارژ کیف پول\n"
        "📚 <b>آموزش اتصال</b> — نصب برنامه و وصل‌شدن"
    )
    if SUPPORT_USERNAME:
        text += f"\n🆘 <b>پشتیبانی</b> — {html.escape(SUPPORT_USERNAME)}"
    return text


def detect_panel_address() -> str:
    """آدرس وب‌پنل را می‌سازد. روی Railway دامنهٔ عمومی استفاده می‌شود،
    در غیر این صورت WEB_PUBLIC_IP/SERVER_IP از تنظیمات سرور."""

    if os.getenv("RAILWAY_PUBLIC_DOMAIN"):
        return f"https://{os.getenv('RAILWAY_PUBLIC_DOMAIN')}/admin"
    public_ip = os.getenv("WEB_PUBLIC_IP") or os.getenv("SERVER_IP", "")
    web_port = os.getenv("WEB_PORT", "8090")
    return f"http://{public_ip}:{web_port}/admin"


# The Web Panel is intentionally able to start without Telegram credentials.
# The Telegram service still requires a valid BOT_TOKEN.
if not BOT_TOKEN and not WEB_ONLY_MODE:
    raise RuntimeError(
        "مقدار BOT_TOKEN داخل فایل .env تنظیم نشده است."
    )


ADMIN_IDS = {
    int(item.strip())
    for item in os.getenv("ADMIN_IDS", "").split(",")
    if item.strip().isdigit()
}


def card_details() -> tuple[str, str]:
    """Card-to-card receipt details, read live so web edits apply at once."""
    return (
        os.getenv("CARD_NUMBER", "").strip() or "شماره کارت تنظیم نشده",
        os.getenv("CARD_OWNER", "").strip() or "نام صاحب کارت تنظیم نشده",
    )


SUPPORT_USERNAME = os.getenv(
    "SUPPORT_USERNAME",
    "",
).strip()


SUPPORT_ID = os.getenv(
    "SUPPORT_ID",
    "",
).strip()

if SUPPORT_USERNAME and not SUPPORT_USERNAME.startswith("@"):
    SUPPORT_USERNAME = "@" + SUPPORT_USERNAME


try:
    AUTO_APPROVE_MINUTES = int(
        os.getenv("AUTO_APPROVE_MINUTES", "30")
    )
except ValueError:
    AUTO_APPROVE_MINUTES = 30


if AUTO_APPROVE_MINUTES < 1:
    AUTO_APPROVE_MINUTES = 30

# AUTO_APPROVE_MINUTES only closes abandoned unpaid orders by default. To also
# auto-approve receipts nobody has reviewed (and credit unreviewed top-ups)
# set AUTO_APPROVE_UNREVIEWED=1. Off by default: with it on, anyone who sends
# any photo gets a subscription once the timer runs out.
AUTO_APPROVE_UNREVIEWED = os.getenv("AUTO_APPROVE_UNREVIEWED", "0").strip().lower() in ("1", "true", "yes", "on")

# An order in 'provisioning' is between two panel calls. If the process dies
# there, nothing would ever touch it again: admins cannot act on that status
# and the worker only looked at pending_admin.
PROVISIONING_STALE_MINUTES = max(1, int(os.getenv("PROVISIONING_STALE_MINUTES", "15") or 15))


REQUIRED_CHANNEL = os.getenv(
    "REQUIRED_CHANNEL",
    "",
).strip()

if REQUIRED_CHANNEL and not REQUIRED_CHANNEL.startswith("@"):
    REQUIRED_CHANNEL = "@" + REQUIRED_CHANNEL


try:
    BACKUP_INTERVAL_HOURS = int(
        os.getenv("BACKUP_INTERVAL_HOURS", "24")
    )
except ValueError:
    BACKUP_INTERVAL_HOURS = 24

if BACKUP_INTERVAL_HOURS < 1:
    BACKUP_INTERVAL_HOURS = 24


# ساختار سیستم‌عامل‌ها و کلاینت‌های آموزش اتصال.
# برای افزودن/حذف سیستم‌عامل یا کلاینت، همین دیکشنری را ویرایش کن.
TUTORIAL_STRUCTURE = {
    "android": {
        "label": "🤖 اندروید",
        "clients": {
            "v2rayng": "v2rayNG",
            "v2box": "v2Box",
            "hiddify": "Hiddify",
        },
    },
    "ios": {
        "label": "🍏 آی‌او‌اس",
        "clients": {
            "v2box": "v2Box",
        },
    },
    "windows": {
        "label": "🖥 ویندوز",
        "clients": {
            "v2rayn": "v2rayN",
            "hiddify": "Hiddify",
        },
    },
}


def get_telegram_proxy() -> str | None:
    proxy = os.getenv("TELEGRAM_PROXY", "").strip()
    return proxy or None


def review_timer_text(kind: str) -> str:
    """The last line of the card-to-card instructions, truthful for the current mode."""
    if AUTO_APPROVE_UNREVIEWED:
        return f"⏱ اگر تا {AUTO_APPROVE_MINUTES} دقیقه رسید بررسی نشود، {kind} خودکار تأیید می‌شود."
    return "⏱ بعد از ارسال رسید، معمولاً در چند دقیقه تأیید می‌شود."


def auto_approve_mode_text() -> str:
    """One line for the admin panel header."""
    if AUTO_APPROVE_UNREVIEWED:
        return f"⏱ تأیید خودکار رسیدهای بررسی‌نشده: روشن ({AUTO_APPROVE_MINUTES} دقیقه)"
    return "⏱ تأیید خودکار رسیدهای بررسی‌نشده: خاموش — هر رسید را خودت تأیید می‌کنی"


BOT_COMMANDS_PUBLIC = (("start", "شروع"), ("help", "راهنما"))


async def set_bot_commands(bot_instance) -> None:
    """Publish the command menu. Best effort: Telegram may be unreachable at start-up."""
    try:
        await bot_instance.set_my_commands([BotCommand(command=command, description=text) for command, text in BOT_COMMANDS_PUBLIC])
    except Exception as error:
        print("Could not publish the command menu:", error, flush=True)


async def delete_webhook_with_retry(bot_instance, attempts: int = 3, base_delay: float = 2.0) -> bool:
    for attempt in range(max(1, attempts)):
        try:
            await bot_instance.delete_webhook(drop_pending_updates=False)
            return True
        except Exception as error:
            if attempt + 1 >= max(1, attempts):
                print("Telegram connection unavailable; polling will retry automatically.")
                return False
            if base_delay > 0:
                await asyncio.sleep(base_delay * (2 ** attempt))
    return False


telegram_proxy = get_telegram_proxy()
try:
    telegram_session = AiohttpSession(proxy=telegram_proxy) if telegram_proxy else None
except (RuntimeError, ValueError) as error:
    raise RuntimeError("TELEGRAM_PROXY تنظیم شده اما قابل استفاده نیست؛ آدرس Proxy را بررسی کن.") from error

# The Bot object is created whenever a token exists, in both modes. Creating it
# opens no connection; only polling does. The web service needs it too: when an
# admin approves an order from the web panel, the config is delivered through
# this object. With WEB_ONLY the panel used to crash with bot=None.
bot = Bot(token=BOT_TOKEN, session=telegram_session) if BOT_TOKEN else None
dp = Dispatcher(storage=MemoryStorage())


# =========================================================
# ابزارها
# =========================================================

def now_text() -> str:
    return datetime.now().isoformat(
        timespec="seconds"
    )


def parse_datetime(value: str):
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None


def parse_telegram_post_link(link: str):
    """
    یک لینک پست کانال تلگرام مثل:
        https://t.me/mychannel/123
        https://t.me/mychannel/123?single
        t.me/c/1234567890/123  (کانال خصوصی)
    را به (chat_id, message_id) تبدیل می‌کند.
    در صورت نامعتبر بودن لینک، None برمی‌گرداند.
    """

    link = link.strip()

    if not link:
        return None

    link = link.split("?")[0].rstrip("/")

    for prefix in (
        "https://t.me/",
        "http://t.me/",
        "https://telegram.me/",
        "http://telegram.me/",
        "t.me/",
        "telegram.me/",
    ):
        if link.startswith(prefix):
            link = link[len(prefix):]
            break
    else:
        return None

    parts = [part for part in link.split("/") if part]

    if len(parts) < 2:
        return None

    # کانال خصوصی: t.me/c/<internal_id>/<message_id>
    if parts[0] == "c" and len(parts) >= 3:
        internal_id = parts[1]
        message_id_str = parts[2]

        if not internal_id.isdigit() or not message_id_str.isdigit():
            return None

        chat_id = "-100" + internal_id
        return chat_id, int(message_id_str)

    # کانال عمومی: t.me/<username>/<message_id>
    username, message_id_str = parts[0], parts[1]

    if not message_id_str.isdigit():
        return None

    chat_id = "@" + username
    return chat_id, int(message_id_str)


# =========================================================
# اتصال به پنل 3x-ui
# =========================================================

class XUIError(RuntimeError):
    """خطای قابل‌نمایش برای ارتباط با پنل 3x-ui."""


# Panel clients make a handful of sequential calls per user action (add
# client, read it back, check status). A shared AsyncClient keeps the TLS
# connection to each panel alive instead of handshaking on every request.
# httpx binds a client to the event loop that first used it, and the tests
# (and nothing else) run several loops in one process, so the cache is keyed
# weakly by the loop object itself. Keying on id(loop) is wrong: CPython
# reuses the address of a closed loop for the next one. In production there
# is exactly one loop.
_HTTP_CLIENTS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _shared_http_client(transport=None) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    per_loop = _HTTP_CLIENTS.get(loop)
    if per_loop is None:
        per_loop = _HTTP_CLIENTS[loop] = {}
    key = id(transport) if transport is not None else None
    client = per_loop.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=8.0),
            transport=transport,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=60.0),
        )
        per_loop[key] = client
    return client


async def close_panel_clients() -> None:
    """Close every pooled panel client of the running loop (used on shutdown)."""
    for client in list(_HTTP_CLIENTS.get(asyncio.get_running_loop(), {}).values()):
        if not client.is_closed:
            await client.aclose()
    _HTTP_CLIENTS.pop(asyncio.get_running_loop(), None)


def normalize_xui_base_url(value: str) -> str:
    value = (value or "").strip().rstrip("/")
    for suffix in ("/panel/api", "/panel"):
        if value.endswith(suffix):
            value = value[: -len(suffix)].rstrip("/")
    return value


def qr_png_bytes(value: str) -> bytes:
    image = qrcode.make(value)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def client_name_exists(name: str) -> bool:
    connection = get_db()
    row = connection.execute(
        "SELECT 1 FROM orders WHERE xui_email = ? LIMIT 1", (name,)
    ).fetchone()
    connection.close()
    return row is not None


def make_client_name(telegram_id: int, order_id: int | str, prefix: str = "user", username: str | None = None) -> str:
    """Return a short client name based on the Telegram username."""
    raw_username = username or str(telegram_id)
    return re.sub(r"[^a-zA-Z0-9_-]", "", raw_username.lstrip("@"))[:32] or f"user{telegram_id}"


def make_client_name_for_user(telegram_id: int, order_id: int | str, prefix: str = "user") -> str:
    user = get_user(telegram_id)
    username = user["username"] if user is not None and user["username"] else None
    base = make_client_name(telegram_id, order_id, username=username)
    if not client_name_exists(base):
        return base
    suffix = 2
    while client_name_exists(f"{base}_{suffix}"):
        suffix += 1
    return f"{base}_{suffix}"


def build_xui_client_payload(email: str, total_gb: float, duration_days: int,
                             telegram_id: int | None, inbound_ids: list[int],
                             now_ms: int | None = None,
                             start_after_first_use: bool = False,
                             sub_id: str | None = None) -> dict:
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    duration_ms = max(0, int(duration_days)) * 86_400_000
    if duration_ms == 0:
        expiry_time = 0
    elif start_after_first_use:
        # 3x-ui interprets a negative expiryTime as a duration that starts
        # when the client makes its first connection.
        expiry_time = -duration_ms
    else:
        expiry_time = now_ms + duration_ms
    return {
        "client": {
            "email": email,
            "subId": sub_id or email,
            "totalGB": int(max(0, total_gb) * 1024**3),
            "expiryTime": expiry_time,
            "tgId": telegram_id,
            "limitIp": 0,
            "limitHwid": 0,
            "enable": True,
        },
        "inboundIds": inbound_ids,
    }


def parse_xui_links_response(data: dict) -> list[str]:
    if not isinstance(data, dict) or not data.get("success"):
        return []
    obj = data.get("obj")
    if isinstance(obj, list):
        return [str(item) for item in obj if item]
    if isinstance(obj, dict):
        links = obj.get("links") or obj.get("obj") or []
        if isinstance(links, list):
            return [str(item) for item in links if item]
    return []


def parse_xui_sub_id(data: dict) -> str | None:
    """Extract subId from all common 3x-ui client-add response shapes."""
    if not isinstance(data, dict) or not data.get("success"):
        return None
    candidates = []

    def collect(value):
        if isinstance(value, dict):
            for key in ("subId", "sub_id", "subID", "subscriptionId", "subscription_id"):
                if value.get(key):
                    candidates.append(value[key])
            for child in value.values():
                if isinstance(child, (dict, list)):
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(data.get("obj"))
    for value in candidates:
        if value:
            return str(value)
    return None


def new_sub_id() -> str:
    """Fallback identifier used by 3x-ui builds that do not return subId."""
    return uuid.uuid4().hex


def build_subscription_url(panel, sub_id: str | None) -> str | None:
    """Build the public subscription URL from a sample URL or template."""
    if not sub_id:
        return None
    if hasattr(panel, "get"):
        template = (
            panel.get("subscription_url")
            or panel.get("panel_subscription_url")
            or panel.get("subscription_template")
            or ""
        )
    else:
        try:
            template = (
                panel["subscription_url"]
                or panel["panel_subscription_url"]
                or panel["subscription_template"]
                or ""
            )
        except (KeyError, IndexError, TypeError):
            template = ""
    template = str(template).strip()
    if not template:
        return None
    token = quote(str(sub_id), safe="")
    if "{sub_id}" in template:
        return template.replace("{sub_id}", token)
    if "{subId}" in template:
        return template.replace("{subId}", token)
    parts = urlsplit(template)
    path = parts.path.rstrip("/")
    if "/sub/" in path:
        path = path[:path.rfind("/sub/") + 5] + token
    elif path.endswith("/sub"):
        path += "/" + token
    else:
        path += "/sub/" + token
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _format_bytes(value: float) -> str:
    value = max(0.0, float(value))
    units = ("B", "GB", "TB")
    amount = value
    unit = units[0]
    if value >= 1024**4:
        amount, unit = value / 1024**4, "TB"
    elif value >= 1024**3:
        amount, unit = value / 1024**3, "GB"
    elif value >= 1024**2:
        amount, unit = value / 1024**2, "MB"
    return f"{amount:.2f} {unit}"


def format_server_status(status: dict) -> str:
    status = status or {}
    mem = status.get("mem") or {}
    disk = status.get("disk") or {}
    xray = status.get("xray") or {}
    return (
        f"🖥 CPU: {float(status.get('cpu') or 0):.1f}%\n"
        f"🧠 RAM: {_format_bytes(mem.get('current', 0))} / {_format_bytes(mem.get('total', 0))}\n"
        f"💽 دیسک: {_format_bytes(disk.get('current', 0))} / {_format_bytes(disk.get('total', 0))}\n"
        f"🚀 Xray: {xray.get('state') or 'نامشخص'}"
        f" ({xray.get('version') or '—'})\n"
        f"🔌 اتصال TCP: {status.get('tcpCount', '—')}"
    )


def qr_png_bytes(value: str) -> bytes:
    image = qrcode.make(value)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def parse_xui_inbounds(data: dict) -> list[dict]:
    if not isinstance(data, dict) or not data.get("success"):
        return []
    items = data.get("obj") or data.get("data") or []
    if isinstance(items, dict):
        items = items.get("inbounds") or items.get("items") or []
    result = []
    for item in items if isinstance(items, list) else []:
        try:
            inbound_id = int(item.get("id"))
        except (TypeError, ValueError, AttributeError):
            continue
        result.append({
            "id": inbound_id,
            "remark": str(item.get("remark") or item.get("tag") or "بدون نام"),
            "protocol": str(item.get("protocol") or "—"),
            "port": item.get("port") or "—",
        })
    return result


def _bytes_to_gb(value: float) -> float:
    return max(0.0, float(value)) / 1024**3


def format_traffic_status(traffic: dict, now_ms: int | None = None) -> str:
    traffic = traffic or {}
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    up = float(traffic.get("up") or 0)
    down = float(traffic.get("down") or 0)
    total = float(traffic.get("total") or 0)
    used = up + down
    volume_text = "نامحدود" if total == 0 else (
        f"{_bytes_to_gb(max(0.0, total - used)):.2f} GB باقی‌مانده از "
        f"{_bytes_to_gb(total):.2f} GB"
    )
    expiry = int(traffic.get("expiryTime") or 0)
    if expiry == 0:
        expiry_text = "بدون انقضا"
    else:
        seconds = max(0, (expiry - now_ms) // 1000)
        days, remainder = divmod(seconds, 86_400)
        expiry_text = f"{days} روز و {remainder // 3_600} ساعت باقی‌مانده"
    return (
        f"📊 حجم مصرف‌شده: {_bytes_to_gb(used):.2f} GB\n"
        f"📦 حجم باقی‌مانده: {volume_text}\n"
        f"⏳ زمان: {expiry_text}\n"
        f"🔌 وضعیت: {'فعال' if traffic.get('enable', True) else 'غیرفعال'}"
    )




def panel_status_snapshot(panel) -> dict:
    """Return safe network/API health data; never include the API token."""
    parsed = urlsplit(normalize_xui_base_url(panel["base_url"]))
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    result = {"reachable": False, "latency_ms": None, "api": "نامشخص", "server_status": None, "inbounds": 0, "error": None}
    if not host:
        result["error"] = "آدرس پنل معتبر نیست."
        return result
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=4):
            result["reachable"] = True
            result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    except (OSError, ValueError) as error:
        result["error"] = "سرور پاسخ نداد."
        return result
    return result


def panel_status_text(panel, status: dict) -> str:
    if status.get("api") != "online":
        return "❌ آفلاین — درخواست API ناموفق بود"
    latency = status.get("latency_ms")
    return f"✅ آنلاین — Ping: {latency} ms | API: آنلاین"


async def fetch_panel_status(panel, transport=None) -> dict:
    """Perform real authenticated API checks and return safe public details."""
    result = {"reachable": False, "latency_ms": None, "api": "offline", "server_status": None, "inbounds": [], "error": None}
    client = panel_client(panel, transport=transport)
    started = time.perf_counter()
    try:
        server_status = await client.get_server_status()
        result["server_status"] = server_status
        result["api"] = "online"
        result["reachable"] = True
        result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    except XUIError as error:
        result["error"] = "دسترسی API پنل ناموفق بود."
        return result
    try:
        result["inbounds"] = await client.list_inbounds()
    except XUIError:
        result["error"] = "API فعال است اما دریافت inboundها ناموفق بود."
    return result


class XUIClient:
    def __init__(self, panel, transport=None):
        self.base_url = normalize_xui_base_url(panel["base_url"])
        self.token = panel["api_token"]
        self.transport = transport
        self.timeout = httpx.Timeout(15.0, connect=8.0)

    def _url(self, path: str) -> str:
        return f"{self.base_url}/panel/api/{path.lstrip('/')}"

    async def _request(self, method: str, path: str, **kwargs):
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self.token}"
        headers.setdefault("Accept", "application/json")
        try:
            client = _shared_http_client(self.transport)
            response = await client.request(method, self._url(path), headers=headers, **kwargs)
        except httpx.HTTPError as error:
            raise XUIError("اتصال به پنل برقرار نشد.") from error
        try:
            data = response.json()
        except ValueError as error:
            raise XUIError(f"پاسخ پنل معتبر نیست (HTTP {response.status_code}).") from error
        if response.status_code >= 400 or not data.get("success", False):
            message = data.get("msg") or data.get("message") or f"HTTP {response.status_code}"
            raise XUIError(f"پنل خطا داد: {message}")
        return data

    async def list_inbounds(self) -> list[dict]:
        try:
            data = await self._request("GET", "inbounds/options")
        except XUIError as error:
            if "HTTP 404" not in str(error):
                raise
            data = await self._request("GET", "inbounds/list")
        result = parse_xui_inbounds(data)
        if not result:
            raise XUIError("پنل هیچ inbound قابل استفاده‌ای برنگرداند.")
        return result

    async def add_client(self, email: str, total_gb: float, duration_days: int,
                         telegram_id: int | None, inbound_ids: list[int],
                         start_after_first_use: bool = False,
                         sub_id: str | None = None) -> dict:
        return await self._request(
            "POST", "clients/add",
            json=build_xui_client_payload(
                email, total_gb, duration_days, telegram_id, inbound_ids,
                start_after_first_use=start_after_first_use,
                sub_id=sub_id,
            ),
        )

    async def get_links(self, email: str) -> list[str]:
        data = await self._request("GET", f"clients/links/{quote(email, safe='')}")
        links = parse_xui_links_response(data)
        if not links:
            raise XUIError("پنل برای این اشتراک لینک اتصال برنگرداند.")
        return links

    async def get_sub_links(self, sub_id: str) -> list[str]:
        data = await self._request("GET", f"clients/subLinks/{quote(sub_id, safe='')}")
        links = parse_xui_links_response(data)
        if not links:
            raise XUIError("پنل برای این subId لینک اتصال برنگرداند.")
        return links

    async def get_client(self, email: str) -> dict:
        data = await self._request("GET", f"clients/get/{quote(email, safe='')}")
        if not isinstance(data.get("obj"), dict):
            raise XUIError("اطلاعات کلاینت از پنل دریافت نشد.")
        return data["obj"]

    async def get_client_sub_id(self, email: str) -> str | None:
        """Find subId from the client endpoint, including nested response shapes."""
        data = await self._request("GET", f"clients/get/{quote(email, safe='')}")
        return parse_xui_sub_id(data)

    async def get_server_status(self) -> dict:
        data = await self._request("GET", "server/status")
        if not isinstance(data.get("obj"), dict):
            raise XUIError("وضعیت سرور از پنل دریافت نشد.")
        return data["obj"]

    async def get_traffic(self, email: str) -> dict:
        data = await self._request("GET", f"clients/traffic/{quote(email, safe='')}")
        traffic = data.get("obj")
        if not isinstance(traffic, dict):
            raise XUIError("اطلاعات مصرف از پنل دریافت نشد.")
        return traffic

    async def delete_client(self, email: str):
        return await self._request("POST", f"clients/del/{quote(email, safe='')}?keepTraffic=0")

    async def get_vpn_name(self) -> str | None:
        """Read the VPN/subscription title configured on the 3x-ui panel."""
        data = None
        for path in ("setting/all", "../setting/all"):
            try:
                data = await self._request("POST", path)
                break
            except XUIError as error:
                if "HTTP 404" in str(error) or "HTTP 405" in str(error):
                    continue
                return None
            except Exception:
                return None
        if not isinstance(data, dict):
            return None
        obj = data.get("obj")
        if isinstance(obj, dict):
            for key in ("subTitle", "title", "brandName", "webTitle"):
                cleaned = _clean_vpn_name(obj.get(key))
                if cleaned:
                    return cleaned
        return None


PANEL_TYPES = {"xui": "3x-ui", "pasarguard": "PasarGuard"}


def panel_type_of(panel) -> str:
    """Panels created before the column existed are all 3x-ui."""
    try:
        value = panel["panel_type"]
    except (KeyError, IndexError, TypeError):
        value = None
    value = (value or "xui").strip().lower()
    return value if value in PANEL_TYPES else "xui"


def panel_client(panel, transport=None):
    """Return the API client matching the panel's type.

    Both clients expose the same methods, so call sites never branch on the
    panel type. For PasarGuard the "inbound ids" of a category are group ids.
    """
    # XUIClient is resolved here (not imported under another name) so that
    # tests and plugins replacing bot.XUIClient keep working. transport is
    # only forwarded when given, for the same reason.
    # Clients are resolved here (not imported under another name) so that tests
    # and plugins replacing bot.XUIClient / bot.PasarGuardClient keep working.
    # transport is only forwarded when given, for the same reason.
    if panel_type_of(panel) == "pasarguard":
        return PasarGuardClient(panel, transport=transport) if transport is not None else PasarGuardClient(panel)
    return XUIClient(panel, transport=transport) if transport is not None else XUIClient(panel)


def _is_truthy_flag(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def pasarguard_username(value: str) -> str:
    """Fit a name to the panel rule: 3-128 chars of [a-zA-Z0-9-_@.]."""
    name = re.sub(r"[^A-Za-z0-9_@.\-]", "", value or "")[:128]
    if len(name) < 3:
        name = (name + "_user") if name else "user_x"
    return name


class PasarGuardClient:
    """Talks to a PasarGuard panel (https://github.com/PasarGuard/panel).

    Keeps the XUIClient method names so the provisioning, trial, status and
    traffic code works for both panel types unchanged.
    """

    def __init__(self, panel, transport=None):
        self.base_url = normalize_xui_base_url(panel["base_url"])
        self.token = panel["api_token"]
        self.transport = transport

    def _url(self, path: str) -> str:
        return f"{self.base_url}/api/{path.lstrip('/')}"

    async def _request(self, method: str, path: str, **kwargs):
        headers = kwargs.pop("headers", {})
        headers["X-Api-Key"] = self.token
        headers.setdefault("Accept", "application/json")
        try:
            client = _shared_http_client(self.transport)
            response = await client.request(method, self._url(path), headers=headers, **kwargs)
        except httpx.HTTPError as error:
            raise XUIError("اتصال به پنل برقرار نشد.") from error
        if response.status_code >= 400:
            raise _pasarguard_error(response)
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError as error:
            raise XUIError(f"پاسخ پنل معتبر نیست (HTTP {response.status_code}).") from error

    # ---- discovery -------------------------------------------------------

    async def list_groups(self) -> list[dict]:
        """Groups this API key may use.

        The simple list is tried first: it needs only groups.read_simple, which
        restricted roles have, and it is already filtered to the role's
        allowed groups. The full list needs groups.read and answers 403 for
        such roles (seen on a real panel).
        """
        try:
            data = await self._request("GET", "groups/simple")
        except PanelError as error:
            if error.status_code not in (404, 405):
                raise
            data = await self._request("GET", "groups")
        groups = data.get("groups") if isinstance(data, dict) else data
        return [group for group in groups or [] if isinstance(group, dict)]

    async def list_inbounds(self) -> list[dict]:
        """Groups, shaped like XUIClient.list_inbounds rows for the pickers."""
        groups = [group for group in await self.list_groups() if not _is_truthy_flag(group.get("is_disabled"))]
        if not groups:
            raise XUIError("پنل هیچ گروه فعالی برنگرداند؛ در پنل PasarGuard یک گروه بساز.")
        return [{
            "id": int(group["id"]),
            "remark": str(group.get("name") or f"group {group['id']}"),
            "protocol": "group",
            "port": f"{len(group.get('inbound_tags') or [])} inbounds",
        } for group in groups]

    # ---- users -----------------------------------------------------------

    async def add_client(self, email: str, total_gb: float, duration_days: int,
                         telegram_id: int | None, inbound_ids: list[int],
                         start_after_first_use: bool = False,
                         sub_id: str | None = None) -> dict:
        username = pasarguard_username(email)
        if len(email or "") > 128:
            raise XUIError("نام کاربری برای پنل PasarGuard طولانی است.")
        if not inbound_ids:
            raise XUIError("برای پنل PasarGuard باید حداقل یک گروه انتخاب شود.")
        body = {
            "username": username,
            "status": "active",
            "data_limit": int(max(0.0, float(total_gb)) * 1024**3),
            "data_limit_reset_strategy": "no_reset",
            "group_ids": [int(value) for value in inbound_ids],
            # expire=0 is the panel's "never expires"; a zero-day plan is unlimited in time.
            "expire": (int(time.time()) + int(duration_days) * 86400) if int(duration_days) > 0 else 0,
        }
        if start_after_first_use:
            # The panel starts the timer at the first connection; expire and
            # on_hold_expire_duration are mutually exclusive.
            duration = max(0, int(duration_days)) * 86400
            if duration <= 0:
                raise XUIError("برای «شروع از اولین اتصال» مدت باید بیشتر از صفر باشد.")
            body["status"] = "on_hold"
            body["on_hold_expire_duration"] = duration
            body.pop("expire")
        data = await self._request("POST", "user", json=body)
        user = dict(data) if isinstance(data, dict) else {}
        # Expose the sub id under the key the shared provisioning code looks
        # for; PasarGuard only returns the full subscription_url.
        user["subId"] = _subscription_token(user.get("subscription_url"))
        return {"success": True, "obj": user}

    async def get_user(self, username: str) -> dict:
        data = await self._request("GET", f"user/{quote(username, safe='')}")
        if not isinstance(data, dict):
            raise XUIError("اطلاعات کاربر از پنل دریافت نشد.")
        return data

    async def get_client(self, email: str) -> dict:
        """User object plus subId/email, which the shared provisioning code reads."""
        user = dict(await self.get_user(email))
        user.setdefault("subId", _subscription_token(user.get("subscription_url")))
        user.setdefault("email", user.get("username") or email)
        return user

    async def get_client_sub_id(self, email: str) -> str | None:
        return _subscription_token((await self.get_user(email)).get("subscription_url"))

    async def get_links(self, email: str) -> list[str]:
        url = (await self.get_user(email)).get("subscription_url")
        if not url:
            raise XUIError("پنل برای این کاربر لینک Subscription برنگرداند.")
        return [str(url)]

    async def get_sub_links(self, sub_id: str) -> list[str]:
        data = await self._request("GET", f"user/by-username/{quote(sub_id, safe='')}")
        url = data.get("subscription_url") if isinstance(data, dict) else None
        if not url:
            raise XUIError("پنل برای این کاربر لینک Subscription برنگرداند.")
        return [str(url)]

    async def get_traffic(self, email: str) -> dict:
        """Adapt the user object to the 3x-ui traffic shape the UI formats."""
        user = await self.get_user(email)
        expiry = 0
        if user.get("expire"):
            try:
                expiry = int(datetime.fromisoformat(str(user["expire"])).timestamp() * 1000)
            except ValueError:
                expiry = 0
        if user.get("status") == "on_hold" and user.get("on_hold_expire_duration"):
            # Not started yet: show the full pending period as remaining time.
            expiry = int((time.time() + int(user["on_hold_expire_duration"])) * 1000)
        return {
            "up": 0,
            "down": int(user.get("used_traffic") or 0),
            "total": int(user.get("data_limit") or 0),
            "expiryTime": expiry,
            "enable": user.get("status") in ("active", "on_hold"),
        }

    async def delete_client(self, email: str):
        return await self._request("DELETE", f"user/{quote(email, safe='')}")

    # ---- server ----------------------------------------------------------

    async def get_server_status(self) -> dict:
        """Adapt /api/system stats to the shape format_server_status expects."""
        data = await self._request("GET", "system")
        if not isinstance(data, dict):
            raise XUIError("وضعیت سرور از پنل دریافت نشد.")
        uptime = int(data.get("uptime_seconds") or 0)
        return {
            "cpu": float(data.get("cpu_usage") or 0),
            "mem": {"current": data.get("mem_used") or 0, "total": data.get("mem_total") or 0},
            "disk": {"current": data.get("disk_used") or 0, "total": data.get("disk_total") or 0},
            "xray": {"state": "running", "version": str(data.get("version") or "—")},
            "tcpCount": f"{data.get('online_users', 0)} آنلاین از {data.get('total_user', 0)}",
        }

    async def test_connection(self) -> dict:
        """Cheapest authenticated call; needs no specific permission."""
        data = await self._request("GET", "admin")
        if not isinstance(data, dict):
            raise XUIError("پاسخ معتبری از پنل دریافت نشد.")
        return data

    async def get_vpn_name(self) -> str | None:
        """Read profile_title / brand title configured on the PasarGuard panel."""
        try:
            data = await self._request("GET", "admin")
        except Exception:
            return None
        if isinstance(data, dict):
            for key in ("profile_title", "brand_title", "title", "site_name", "name"):
                cleaned = _clean_vpn_name(data.get(key))
                if cleaned:
                    return cleaned
        return None


def _subscription_token(url) -> str | None:
    if not url:
        return None
    path = urlsplit(str(url)).path.rstrip("/")
    return path.rsplit("/", 1)[-1] or None


_VPN_NAME_CACHE: dict[str, tuple[float, str | None]] = {}
_VPN_NAME_TTL_SECONDS = 300.0
_VPN_NAME_SUB_TTL_SECONDS = 600.0
_GENERIC_VPN_TITLES = {
    "subscription",
    "sub",
    "vpn",
    "panel",
    "login",
    "sign in",
    "admin",
    "dashboard",
    "error",
    "not found",
    "404",
    "404 not found",
    "403 forbidden",
    "500 internal server error",
    "502 bad gateway",
    "503 service unavailable",
    "pasarguard",
    "pasar guard",
    "3x-ui",
    "x-ui",
    "sanaei",
    "marzban",
    "v2ray",
    "xray",
    "index",
    "home",
    "page",
    "loading",
    "redirecting",
    "access denied",
    "forbidden",
    "unauthorized",
    "bad gateway",
    "service unavailable",
    "ربات",
}
_VPN_TITLE_SPLIT_RE = re.compile(r"\s*(?::|：|\||—|–| - )\s*")
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_META_NAME_RE = re.compile(
    r"<meta\b[^>]*\b(?:name|property)\s*=\s*['\"]([^'\"]+)['\"][^>]*\bcontent\s*=\s*['\"]([^'\"]+)['\"][^>]*>",
    re.IGNORECASE,
)
_HTML_META_CONTENT_FIRST_RE = re.compile(
    r"<meta\b[^>]*\bcontent\s*=\s*['\"]([^'\"]+)['\"][^>]*\b(?:name|property)\s*=\s*['\"]([^'\"]+)['\"][^>]*>",
    re.IGNORECASE,
)
_HTML_META_VPN_KEYS = {"application-name", "og:site_name", "og:title", "apple-mobile-web-app-title"}
_HTML_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)


def clear_vpn_name_cache() -> None:
    _VPN_NAME_CACHE.clear()


def _clean_vpn_name(value, *, strip_suffix: bool = False) -> str | None:
    if value is None:
        return None
    text = html.unescape(str(value))
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n-–—|:：·•")
    if not text or len(text) > 64:
        return None
    if strip_suffix:
        parts = [p.strip(" -–—|:：·•") for p in _VPN_TITLE_SPLIT_RE.split(text) if p.strip(" -–—|:：·•")]
        if parts:
            text = parts[0]
    low = text.lower()
    if low in _GENERIC_VPN_TITLES or low in BRAND_DEFAULT.lower() or low == "lite" or low == "lite bot":
        return None
    if low.isdigit() or re.fullmatch(r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/.*)?", low):
        return None
    if re.fullmatch(r"(?:error|http)\s*\d{3}.*", low):
        return None
    return text


def extract_vpn_name_from_headers(headers) -> str | None:
    """Extract VPN/brand name from HTTP Profile-Title / X-Profile-Title headers."""
    if not headers:
        return None
    items = headers.items() if hasattr(headers, "items") else list(headers)
    for k, v in items:
        key = str(k or "").strip().lower()
        if key not in ("profile-title", "x-profile-title", "x-brand-name"):
            continue
        raw = str(v or "").strip()
        if not raw:
            continue
        if raw.lower().startswith("base64:"):
            payload = raw[7:].strip()
            try:
                padded = payload + ("=" * ((4 - len(payload) % 4) % 4))
                decoded = base64.b64decode(padded).decode("utf-8", errors="ignore")
                cleaned = _clean_vpn_name(decoded)
                if cleaned:
                    return cleaned
            except Exception:
                continue
        cleaned = _clean_vpn_name(raw)
        if cleaned:
            return cleaned
    return None


def extract_vpn_name_from_html(raw_html: str) -> str | None:
    """Extract VPN name from a web subscription page (<title>, meta tags, or <h1>)."""
    if not raw_html or not isinstance(raw_html, str):
        return None
    m = _HTML_TITLE_RE.search(raw_html)
    if m:
        cleaned = _clean_vpn_name(m.group(1), strip_suffix=True)
        if cleaned:
            return cleaned
    for rx, key_grp, val_grp in ((_HTML_META_NAME_RE, 1, 2), (_HTML_META_CONTENT_FIRST_RE, 2, 1)):
        for match in rx.finditer(raw_html):
            meta_key = match.group(key_grp).strip().lower()
            if meta_key in _HTML_META_VPN_KEYS:
                cleaned = _clean_vpn_name(match.group(val_grp), strip_suffix=True)
                if cleaned:
                    return cleaned
    h1 = _HTML_H1_RE.search(raw_html)
    if h1:
        h1_text = re.sub(r"<[^>]+>", " ", h1.group(1))
        cleaned = _clean_vpn_name(h1_text, strip_suffix=True)
        if cleaned:
            return cleaned
    return None


async def detect_vpn_name_from_subscription(
    sub_url: str,
    *,
    transport=None,
    use_cache: bool = True,
) -> str | None:
    """Fetch a subscription web page (read-only GET) and detect its VPN name."""
    clean_url = (sub_url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        return None
    cache_key = f"sub:{clean_url}"
    now_m = time.monotonic()
    if use_cache and cache_key in _VPN_NAME_CACHE:
        exp, val = _VPN_NAME_CACHE[cache_key]
        if now_m < exp:
            return val
    detected: str | None = None
    try:
        client = _shared_http_client(transport)
        resp = await client.get(
            clean_url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; SubscriptionCard/1.0)",
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            },
            timeout=httpx.Timeout(3.0, connect=2.0),
            follow_redirects=True,
        )
        if resp.status_code == 200:
            detected = extract_vpn_name_from_headers(resp.headers)
            if not detected:
                ctype = (resp.headers.get("content-type") or "").lower()
                is_non_html = bool(ctype) and not any(tok in ctype for tok in ("html", "xml", "text/plain"))
                if not is_non_html:
                    detected = extract_vpn_name_from_html(resp.text[:65536])
    except Exception:
        detected = None
    if use_cache:
        _VPN_NAME_CACHE[cache_key] = (now_m + _VPN_NAME_SUB_TTL_SECONDS, detected)
    return detected


async def _resolve_explicit_bot_card_brand(get_setting_fn=None) -> tuple[str | None, str | None]:
    getter = get_setting_fn or get_bot_setting
    explicit_card = _clean_vpn_name(getter("usage_card_brand_name", ""))
    if explicit_card:
        return explicit_card, "usage_card_setting"
    web_brand = _clean_vpn_name(getter(BRAND_SETTING, ""))
    if web_brand:
        return web_brand, "web_panel_setting"
    return None, None


async def resolve_card_vpn_name(
    order=None,
    *,
    client=None,
    sub_url: str | None = None,
    get_setting_fn=None,
    transport=None,
    probe_sub: bool = True,
    use_cache: bool = True,
) -> tuple[str, str]:
    """Detect the VPN name for a usage card without ever using a default or first panel name.

    Precedence:
    1. Explicit card/web-panel brand override set by admin in bot web panel
    2. Live panel API title (PasarGuard /api/admin profile_title, 3x-ui subTitle)
    3. Order's subscription web page (<title> / Profile-Title header)
    4. Panel's sample subscription web page (3x-ui panels)
    5. Order's own panel display name in xui_panels (never the first panel)
    6. Empty string "" (never "ربات" or "Lite")
    """
    explicit, source = await _resolve_explicit_bot_card_brand(get_setting_fn)
    if explicit:
        return explicit, source or "usage_card_setting"

    panel_base = ""
    panel_type = ""
    panel_name = ""
    panel_sub = ""
    panel_token = ""
    if order is not None:
        try:
            panel_base = normalize_xui_base_url(order["base_url"] or "") if order["base_url"] else ""
            panel_type = panel_type_of(order)
            panel_name = _clean_vpn_name(order["panel_name"]) or ""
            panel_sub = str(order["subscription_url"] or "").strip()
            panel_token = str(order["api_token"] or "")
        except (KeyError, IndexError, TypeError):
            pass

    # 2. Live panel API title (cached per panel URL)
    api_cache_key = f"api:{panel_type}:{panel_base}:{panel_token[-6:]}"
    now_m = time.monotonic()
    if panel_base and client is not None and hasattr(client, "get_vpn_name"):
        cached_entry = _VPN_NAME_CACHE.get(api_cache_key) if use_cache else None
        if cached_entry is not None and now_m < cached_entry[0]:
            api_title = cached_entry[1]
        else:
            try:
                api_title = _clean_vpn_name(await client.get_vpn_name())
            except Exception:
                api_title = None
            if use_cache:
                _VPN_NAME_CACHE[api_cache_key] = (now_m + _VPN_NAME_TTL_SECONDS, api_title)
        if api_title:
            return api_title, "panel_api"

    # 3. Order's subscription web page
    clean_sub = (sub_url or "").strip()
    if probe_sub and clean_sub.startswith(("http://", "https://")):
        sub_title = await detect_vpn_name_from_subscription(clean_sub, transport=transport, use_cache=use_cache)
        if sub_title:
            return sub_title, "subscription_page"

    # 4. Panel's sample subscription page (3x-ui)
    if probe_sub and panel_type == "xui" and panel_sub.startswith(("http://", "https://")):
        tpl_sub = panel_sub.replace("{sub_id}", "sample")
        sub_title = await detect_vpn_name_from_subscription(tpl_sub, transport=transport, use_cache=use_cache)
        if sub_title:
            return sub_title, "subscription_page"

    # 5. Order's own panel display name (never another/first panel)
    if panel_name:
        return panel_name, "panel_name"

    return "", ""


async def detect_panel_vpn_name(
    *,
    get_setting_fn=None,
    transport=None,
    probe_sub: bool = True,
    use_cache: bool = True,
) -> tuple[str, str]:
    """Detect the VPN name from configured web panels (for admin preview/settings)."""
    explicit, source = await _resolve_explicit_bot_card_brand(get_setting_fn)
    if explicit:
        return explicit, source or "usage_card_setting"

    con = get_db()
    try:
        panels = con.execute(
            "SELECT id, name, base_url, api_token, panel_type, subscription_url "
            "FROM xui_panels WHERE active = 1 ORDER BY id ASC"
        ).fetchall()
    finally:
        con.close()
    if not panels:
        return "", ""

    # Pass 1: Prefer an actual VPN title reported by any active panel's API
    for p in panels:
        if not p["base_url"] or not p["api_token"]:
            continue
        try:
            detected, src = await resolve_card_vpn_name(
                p,
                client=panel_client(p, transport=transport),
                sub_url="",
                get_setting_fn=get_setting_fn,
                transport=transport,
                probe_sub=False,
                use_cache=use_cache,
            )
            if detected and src == "panel_api":
                return detected, src
        except Exception:
            continue

    # Pass 2: Try detecting from any active panel's subscription web page
    if probe_sub:
        for p in panels:
            sub = str(p["subscription_url"] or "").strip()
            if sub.startswith(("http://", "https://")):
                detected = await detect_vpn_name_from_subscription(
                    sub.replace("{sub_id}", "sample"),
                    transport=transport,
                    use_cache=use_cache,
                )
                if detected:
                    return detected, "subscription_page"

    # Pass 3: If exactly one active panel exists, use its configured panel name
    if len(panels) == 1:
        single_name = _clean_vpn_name(panels[0]["name"])
        if single_name:
            return single_name, "panel_name"

    return "", ""


class PanelError(XUIError):
    """A panel error that keeps the HTTP status for callers that need it."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _pasarguard_error(response: httpx.Response) -> PanelError:
    """Map an error response to a Persian message.

    A 404 is only reported as a missing user when the panel says so. Starlette
    answers a bare "Not Found" for unknown routes, so an older panel without
    an endpoint must not produce "user not found".
    """
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = None
    if isinstance(detail, dict):  # 422: {"detail": {"field": "message"}}
        detail = "؛ ".join(f"{key}: {value}" for key, value in detail.items())
    if isinstance(detail, list):
        detail = "؛ ".join(str(item.get("msg", item)) if isinstance(item, dict) else str(item) for item in detail)
    detail = str(detail) if detail else ""
    status = response.status_code
    if status == 401:
        message = "API Key یا نام کاربری پنل اشتباه است."
    elif status == 403:
        message = f"دسترسی این API Key کافی نیست ({detail})." if detail else "دسترسی این API Key کافی نیست."
    elif status == 404 and detail.startswith("User not found"):
        message = "کاربر در پنل پیدا نشد."
    elif status == 404 and detail.startswith("Group not found"):
        message = "گروه انتخاب‌شده در پنل پیدا نشد؛ گروه‌های دسته‌بندی را دوباره انتخاب کن."
    else:
        message = f"پنل خطا داد: {detail}" if detail else f"پنل خطا داد (HTTP {status})."
    return PanelError(message, status)


_extra_admin_ids_cache: set[int] = set()


def load_extra_admins():
    """کش ادمین‌های اضافه‌شده از دیتابیس را در حافظه بارگذاری می‌کند."""

    global _extra_admin_ids_cache

    connection = get_db()

    rows = connection.execute(
        "SELECT telegram_id FROM admins"
    ).fetchall()

    connection.close()

    _extra_admin_ids_cache = {
        row["telegram_id"] for row in rows
    }


def is_admin(user_id: int) -> bool:
    return (
        user_id in ADMIN_IDS
        or user_id in _extra_admin_ids_cache
    )


@dp.message(F.text == "🧩 چیدمان دکمه‌ها")
async def button_layout_handler(message: Message, state: FSMContext):
    """#13: the button existed in the keyboard without any handler."""
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    if os.getenv("WEB_ONLY", "0") == "1":
        url = f"http://{os.getenv('WEB_HOST', '127.0.0.1')}:{os.getenv('WEB_PORT', '8090')}/admin?section=home"
        await message.answer(
            f"🧩 چیدمان دکمه‌های ربات از وب‌پنل تنظیم می‌شود:\n{html.escape(url)}\n\n"
            "در بخش «دکمه‌های ربات» هر ردیف را با کشیدن بچین و ذخیره کن.",
            reply_markup=admin_more_keyboard,
            disable_web_page_preview=True,
        )
        return
    await message.answer(
        f"🧩 چیدمان دکمه‌های ربات از وب‌پنل تنظیم می‌شود:\n{html.escape(detect_panel_address())}\n\n"
        "در بخش «دکمه‌های ربات» هر ردیف را با کشیدن بچین و ذخیره کن.",
        reply_markup=admin_more_keyboard,
        disable_web_page_preview=True,
    )


def admin_ids_for_notifications() -> list[int]:
    """Every admin: the ones from .env plus the ones added in the bot.

    Admins added through 🛡 ادمین‌ها must receive receipts, top-ups, backups and
    worker notices exactly like the env admins: they pass is_admin() and are
    expected to moderate.
    """
    return sorted(ADMIN_IDS | _extra_admin_ids_cache)


async def notify_admins(message: str, parse_mode: str | None = None, keyboard=None) -> None:
    """Send a text notice to every admin; one unreachable admin never blocks the rest."""
    for admin_id in admin_ids_for_notifications():
        try:
            await bot.send_message(admin_id, message, parse_mode=parse_mode, reply_markup=keyboard) if keyboard else await bot.send_message(admin_id, message, parse_mode=parse_mode)
        except Exception as error:
            print(f"Could not reach admin {admin_id}: {error}", flush=True)


def is_super_admin(user_id: int) -> bool:
    """
    سوپرادمین یعنی همان‌هایی که از طریق ENV (ADMIN_IDS) تنظیم
    شده‌اند. فقط سوپرادمین‌ها می‌توانند ادمین اضافه/حذف کنند.
    """
    return user_id in ADMIN_IDS


def add_admin(telegram_id: int, added_by: int) -> bool:
    connection = get_db()

    try:
        connection.execute(
            """
            INSERT INTO admins (
                telegram_id,
                added_by,
                added_at
            )
            VALUES (?, ?, ?)
            """,
            (
                telegram_id,
                added_by,
                now_text(),
            ),
        )

        connection.commit()

    except sqlite3.IntegrityError:
        connection.close()
        return False

    connection.close()

    _extra_admin_ids_cache.add(telegram_id)
    return True


def remove_admin(telegram_id: int) -> bool:
    connection = get_db()

    cursor = connection.execute(
        """
        DELETE FROM admins
        WHERE telegram_id = ?
        """,
        (telegram_id,),
    )

    connection.commit()
    connection.close()

    removed = cursor.rowcount > 0

    _extra_admin_ids_cache.discard(telegram_id)
    return removed


def delete_xui_panel(panel_id: int) -> tuple[bool, str]:
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        panel = connection.execute("SELECT name FROM xui_panels WHERE id = ?", (panel_id,)).fetchone()
        if panel is None:
            connection.rollback()
            return False, "پنل پیدا نشد."
        linked_product_count = connection.execute(
            """
            SELECT COUNT(*)
            FROM products
            WHERE category_id IN (SELECT id FROM categories WHERE panel_id = ?)
              AND active = 1
            """,
            (panel_id,),
        ).fetchone()[0]
        # با حذف پنل، محصولات وابسته قابل فروش نمی‌مانند؛ آن‌ها را غیرفعال
        # و از دسته‌بندی جدا می‌کنیم تا حذف بدون خطای وابستگی انجام شود.
        connection.execute(
            """
            UPDATE products
            SET active = 0, category_id = NULL
            WHERE category_id IN (SELECT id FROM categories WHERE panel_id = ?)
            """,
            (panel_id,),
        )
        connection.execute("DELETE FROM xui_panel_settings WHERE panel_id = ?", (panel_id,))
        connection.execute("DELETE FROM categories WHERE panel_id = ?", (panel_id,))
        connection.execute("DELETE FROM xui_panels WHERE id = ?", (panel_id,))
        connection.commit()
        suffix = f" {linked_product_count} محصول وابسته غیرفعال شد." if linked_product_count else ""
        return True, f"پنل «{panel['name']}» حذف شد.{suffix}"
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_all_admins():
    """
    لیست همه ادمین‌ها را برمی‌گرداند: سوپرادمین‌های ENV و
    ادمین‌های اضافه‌شده از دیتابیس، به‌همراه نوعشان.
    """

    connection = get_db()

    rows = connection.execute(
        """
        SELECT telegram_id, added_at
        FROM admins
        ORDER BY id ASC
        """
    ).fetchall()

    connection.close()

    admins = [
        {
            "telegram_id": admin_id,
            "type": "super",
            "added_at": None,
        }
        for admin_id in sorted(ADMIN_IDS)
    ]

    admins.extend(
        {
            "telegram_id": row["telegram_id"],
            "type": "extra",
            "added_at": row["added_at"],
        }
        for row in rows
    )

    return admins


def _sync_required_channel_legacy_var() -> None:
    """Keep module-level REQUIRED_CHANNEL aligned with active DB channels for legacy callers/tests."""
    global REQUIRED_CHANNEL
    active = membership_mod.list_required_channels(get_db, active_only=True)
    if active:
        REQUIRED_CHANNEL = active[0]["chat_id"]
    elif is_membership_globally_enabled(get_bot_setting):
        REQUIRED_CHANNEL = ""
    else:
        REQUIRED_CHANNEL = ""


async def check_user_required_channels(
    user_id: int,
    *,
    force: bool = False,
    cache: MembershipCache | None = None,
) -> membership_mod.MembershipCheckResult:
    """Multi-channel membership check with TTL cache, admin exemption, and fail-open alerts."""
    if is_admin(user_id):
        return membership_mod.MembershipCheckResult(passed=True, missing_channels=[], failed_open_channels=[])

    if not is_membership_globally_enabled(get_bot_setting):
        return membership_mod.MembershipCheckResult(passed=True, missing_channels=[], failed_open_channels=[])

    channels = membership_mod.list_required_channels(get_db, active_only=True)
    if not channels:
        if REQUIRED_CHANNEL:
            channels = [{
                "id": 0,
                "chat_id": REQUIRED_CHANNEL,
                "title": REQUIRED_CHANNEL.lstrip("@"),
                "invite_link": f"https://t.me/{REQUIRED_CHANNEL.lstrip('@')}",
                "is_private": 0,
                "active": 1,
            }]
        else:
            return membership_mod.MembershipCheckResult(passed=True, missing_channels=[], failed_open_channels=[])

    ttl = get_membership_cache_ttl(
        get_bot_setting,
        os.getenv("REQUIRED_CHANNEL_CACHE_TTL", "45"),
    )
    result = await check_user_membership(
        bot,
        user_id,
        channels,
        cache=cache if cache is not None else membership_cache,
        cache_ttl=ttl,
        force=force,
    )

    if result.failed_open_channels and bot is not None:
        cooldown = get_membership_alert_cooldown(
            get_bot_setting,
            os.getenv("REQUIRED_CHANNEL_ALERT_COOLDOWN", "1800"),
        )
        for item in result.failed_open_channels:
            ch = item["channel"]
            ch_key = str(ch.get("chat_id") or ch.get("id") or "unknown")
            if alert_rate_limiter.should_alert(ch_key, cooldown_seconds=cooldown):
                try:
                    await notify_admins(
                        format_fail_open_alert(ch, item["error"]),
                        parse_mode="HTML",
                    )
                except Exception as notify_err:
                    print(f"[membership] failed to alert admins: {notify_err}", flush=True)

    return result


async def is_channel_member(user_id: int, *, force: bool = False) -> bool:
    """
    بررسی می‌کند کاربر عضو همه کانال‌های اجباری فعال هست یا نه.
    شامل کش کوتاه (پیش‌فرض ۴۵ ثانیه)، معافیت ادمین و fail-open در خطاهای تلگرام.
    """
    result = await check_user_required_channels(user_id, force=force)
    return result.passed


def join_channel_keyboard(channels: list[dict] | None = None, next_action: str = "start"):
    if channels is None:
        channels = membership_mod.list_required_channels(get_db, active_only=True)
        if not channels and REQUIRED_CHANNEL:
            channels = [{
                "id": 0,
                "chat_id": REQUIRED_CHANNEL,
                "title": REQUIRED_CHANNEL.lstrip("@"),
                "invite_link": f"https://t.me/{REQUIRED_CHANNEL.lstrip('@')}",
                "is_private": 0,
                "active": 1,
            }]
    rows = []
    for idx, ch in enumerate(channels, start=1):
        url = get_channel_url(ch)
        if not url:
            continue
        rows.append([
            InlineKeyboardButton(
                text=build_channel_button_label(ch, idx),
                url=url,
            )
        ])
    safe_action = (next_action or "start")[:40]
    rows.append([
        InlineKeyboardButton(
            text=tr("join_btn_check"),
            callback_data=f"check_join:{safe_action}",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_db():
    global DATABASE_FILE
    DATABASE_FILE = Path(DATABASE_FILE)
    DATABASE_FILE.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        DATABASE_FILE,
        timeout=30,
    )

    connection.row_factory = sqlite3.Row
    connection.execute(
        "PRAGMA foreign_keys = ON"
    )

    return connection


def save_user(user):
    connection = get_db()

    connection.execute(
        """
        INSERT INTO users (
            telegram_id,
            username,
            first_name,
            created_at,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(telegram_id)
        DO UPDATE SET
            username = excluded.username,
            first_name = excluded.first_name,
            updated_at = excluded.updated_at
        """,
        (
            user.id,
            user.username,
            user.first_name,
            now_text(),
            now_text(),
        ),
    )

    connection.commit()
    connection.close()


# =========================================================
# ساخت دیتابیس
# =========================================================

PRODUCT_REQUIRED_COLUMNS = (
    ("kind", "TEXT NOT NULL DEFAULT 'product'"),
    ("price_per_gb", "REAL"),
    ("max_volume_gb", "REAL"),
    ("max_days", "INTEGER"),
    ("extra_30d_discount_percent", "REAL"),
    ("sort_order", "INTEGER"),
    ("name_key", "TEXT"),
)


def ensure_product_columns(connection) -> None:
    """Guarantee the columns the shop pages read, whatever shape the database is.

    The startup migration is best-effort (each ALTER is swallowed so one bad
    step cannot block the boot); on a volume whose table predates a column the
    page then died with KeyError. This adds any missing column on the spot and
    backfills the defaults, and is cheap to call again.
    """
    try:
        existing = {row[1] for row in connection.execute("PRAGMA table_info(products)")}
    except sqlite3.Error:
        return
    for column, definition in PRODUCT_REQUIRED_COLUMNS:
        if column in existing:
            continue
        try:
            connection.execute(f"ALTER TABLE products ADD COLUMN {column} {definition}")
            connection.commit()
        except sqlite3.OperationalError as error:
            print(f"schema heal: could not add {column}: {error}", flush=True)
            continue
        if column == "name_key":
            connection.execute("UPDATE products SET name_key = name WHERE name_key IS NULL")
        if column == "sort_order":
            connection.execute("UPDATE products SET sort_order = 100 WHERE sort_order IS NULL")
        connection.commit()


def init_database():
    connection = get_db()
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                username TEXT,
                first_name TEXT,
                balance REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        # افزودن ستون balance برای دیتابیس‌های قدیمی که این ستون را ندارند
        try:
            connection.execute(
                "ALTER TABLE users ADD COLUMN balance REAL NOT NULL DEFAULT 0"
            )
            connection.commit()
        except sqlite3.OperationalError:
            pass

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS xui_panels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                base_url TEXT NOT NULL,
                api_token TEXT NOT NULL,
                subscription_url TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )

        # ستون‌های افزوده‌شده برای دیتابیس‌های قدیمی
        try:
            connection.execute("ALTER TABLE xui_panels ADD COLUMN subscription_url TEXT")
            connection.commit()
        except sqlite3.OperationalError:
            pass

        # نوع پنل مشخص می‌کند کدام کلاینت API استفاده شود. پنل‌های قدیمی
        # همگی 3x-ui هستند؛ PasarGuard بعداً از وب‌پنل یا ربات اضافه می‌شود.
        try:
            connection.execute("ALTER TABLE xui_panels ADD COLUMN panel_type TEXT NOT NULL DEFAULT 'xui'")
            connection.commit()
        except sqlite3.OperationalError:
            pass

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS xui_panel_settings (
                panel_id INTEGER PRIMARY KEY,
                subscription_template TEXT,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(panel_id) REFERENCES xui_panels(id)
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                panel_id INTEGER,
                inbound_ids TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY(panel_id)
                    REFERENCES xui_panels(id)
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                -- uniqueness of LIVE names is the partial unique index on name_key;
                -- the column-level UNIQUE here would also bind soft-deleted rows and
                -- block re-creating a product with the same name
                name TEXT NOT NULL,
                duration_days INTEGER NOT NULL,
                volume_gb REAL NOT NULL,
                price REAL NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                category_id INTEGER,
                created_at TEXT NOT NULL,
                FOREIGN KEY(category_id)
                    REFERENCES categories(id)
            )
            """
        )

        # کانفیگ دلخواه یک قلمِ جدا در همین جدول است (kind='custom'):
        #   volume_gb / duration_days = حداقل حجم / حداقل مدت (مدت همیشه ۱)
        #   price                     = کوچک‌ترین بسته (حداقل حجم × قیمت هر گیگ)؛ فقط برای نمایش
        #   price_per_gb              = قیمت هر گیگ
        #   max_volume_gb / max_days  = حداکثر حجم / حداکثر مدت
        #   extra_30d_discount_percent = درصد تخفیف به ازای هر ۳۰ روزِ بیش از ۳۰ روزِ اول
        # price_per_30_days و price_per_day از مدل‌های قبلی مانده‌اند و خوانده نمی‌شوند.
        for column in (
            "kind TEXT NOT NULL DEFAULT 'product'", "price_per_gb REAL", "price_per_30_days REAL",
            "price_per_day REAL", "max_volume_gb REAL", "max_days INTEGER", "extra_30d_discount_percent REAL",
            "sort_order INTEGER",
            "name_key TEXT",
        ):
            try:
                connection.execute(f"ALTER TABLE products ADD COLUMN {column}")
                connection.commit()
            except sqlite3.OperationalError:
                pass

        ensure_product_columns(connection)

        # افزودن ستون category_id برای دیتابیس‌های قدیمی
        try:
            connection.execute(
                "ALTER TABLE products ADD COLUMN category_id INTEGER"
            )
            connection.commit()
        except sqlite3.OperationalError:
            pass

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                config TEXT UNIQUE NOT NULL,
                product_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                added_at TEXT NOT NULL,
                sold_to INTEGER,
                sold_at TEXT,
                FOREIGN KEY(product_id)
                    REFERENCES products(id)
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                amount REAL NOT NULL,

                status TEXT NOT NULL,

                proof_type TEXT,
                proof_file_id TEXT,
                proof_text TEXT,

                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,

                approved_at TEXT,
                approved_by INTEGER,

                rejected_at TEXT,
                rejected_by INTEGER,

                delivered_config TEXT,
                xui_email TEXT,
                subscription_url TEXT,
                sub_id TEXT,
                duration_days INTEGER,
                volume_gb REAL,

                FOREIGN KEY(product_id)
                    REFERENCES products(id)
            )
            """
        )
        # اسنپ‌شات مدت/حجم در لحظه خرید روی خود سفارش ثبت می‌شود تا
        # تغییر یا حذف محصول بعدی روی سفارش‌های قدیمی اثر نگذارد.

        # افزودن ستون‌های اشتراک برای دیتابیس‌های قدیمی
        for column in ("subscription_url", "sub_id", "duration_days", "volume_gb"):
            try:
                connection.execute(f"ALTER TABLE orders ADD COLUMN {column} TEXT")
                connection.commit()
            except sqlite3.OperationalError:
                pass

        # افزودن ستون‌های کد تخفیف روی سفارش‌ها (افزایشی و ایمن روی دیتابیس زنده)
        for column, definition in (
            ("discount_code", "TEXT"),
            ("discount_code_id", "INTEGER"),
            ("original_amount", "REAL"),
            ("discount_amount", "REAL NOT NULL DEFAULT 0"),
        ):
            try:
                connection.execute(f"ALTER TABLE orders ADD COLUMN {column} {definition}")
                connection.commit()
            except sqlite3.OperationalError:
                pass

        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_products_live_name
            ON products(name_key) WHERE name_key IS NOT NULL
            """
        )
        # backfill: every existing row gets its name as the live-name key; the delete
        # path then rewrites it to name##id, freeing the name for reuse
        connection.execute(
            "UPDATE products SET name_key = name WHERE name_key IS NULL"
        )
        connection.execute(
            "UPDATE products SET sort_order = 100 WHERE sort_order IS NULL"
        )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_orders_status
            ON orders(status)
            """
        )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_inventory_product_status
            ON inventory(product_id, status)
            """
        )

        # ---- جداول تست رایگان (کاملاً جدا از موجودی فروش) ----

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS trial_inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                config TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                added_at TEXT NOT NULL,
                given_to INTEGER,
                given_at TEXT
            )
            """
        )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_trial_inventory_status
            ON trial_inventory(status)
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS trial_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                config TEXT NOT NULL,
                claimed_at TEXT NOT NULL
            )
            """
        )

        # ---- تراکنش‌های کیف پول ----

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS wallet_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                type TEXT NOT NULL,
                note TEXT,
                admin_id INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )

        # ---- درخواست‌های شارژ کیف پول (کارت‌به‌کارت) ----

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS topup_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                amount REAL NOT NULL,

                status TEXT NOT NULL,

                proof_type TEXT,
                proof_file_id TEXT,
                proof_text TEXT,

                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,

                approved_at TEXT,
                approved_by INTEGER,

                rejected_at TEXT,
                rejected_by INTEGER
            )
            """
        )

        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_topup_status
            ON topup_requests(status)
            """
        )

        # ---- ویدیوهای آموزش اتصال (بر اساس سیستم‌عامل + کلاینت) ----

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tutorial_videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                os_key TEXT NOT NULL,
                client_key TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(os_key, client_key)
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS trial_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                category_id INTEGER,
                duration_days INTEGER NOT NULL DEFAULT 1,
                volume_gb REAL NOT NULL DEFAULT 1,
                active INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(category_id) REFERENCES categories(id)
            )
            """
        )

        # نمایندگان فروش (groundwork): تخفیف درصدی برای هر کاربر؛ flows بعداً.
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS resellers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                discount_percent INTEGER NOT NULL DEFAULT 0 CHECK (discount_percent BETWEEN 0 AND 100),
                note TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )

        # متن دکمه/پنل نمایندگی؛ ادمین در وب‌پنل ویرایش می‌کند و در تلگرام نمایش داده می‌شود.
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

        # درگاه‌های پرداخت جانبی (groundwork): crypto و سرویس‌های ریالی دیگر؛
        # تا وقتی enabled=0 باشد از دید کاربر پنهان‌اند و فقط کارت‌به‌کارت فعال است.
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS payment_providers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 0,
                config_json TEXT,
                created_at TEXT NOT NULL
            )
            """
        )

        for column, definition in (
            ("xui_email", "TEXT"),
            ("category_id", "INTEGER"),
            ("status", "TEXT NOT NULL DEFAULT 'active'"),
        ):
            try:
                connection.execute(f"ALTER TABLE trial_claims ADD COLUMN {column} {definition}")
                connection.commit()
            except sqlite3.OperationalError:
                pass

        # ---- ادمین‌های افزوده‌شده از داخل ربات ----
        # ادمین‌های اصلی (سوپرادمین) همچنان از ENV (ADMIN_IDS) خوانده
        # می‌شوند و قابل حذف از این جدول نیستند.

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                added_by INTEGER,
                added_at TEXT NOT NULL
            )
            """
        )

        # ---- کانال‌های عضویت اجباری (چندکاناله) ----
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS required_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                invite_link TEXT,
                is_private INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 100,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_required_channels_active_sort
            ON required_channels(active, sort_order, id)
            """
        )

        # ---- سیستم کد تخفیف ----
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS discount_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                discount_type TEXT NOT NULL CHECK (discount_type IN ('percent', 'fixed')),
                discount_value REAL NOT NULL,
                max_discount_amount REAL,
                starts_at TEXT,
                expires_at TEXT,
                usage_limit_total INTEGER,
                usage_limit_per_user INTEGER,
                min_order_amount REAL NOT NULL DEFAULT 0,
                allowed_product_ids TEXT,
                new_users_only INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                note TEXT,
                used_count INTEGER NOT NULL DEFAULT 0,
                reserved_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_discount_codes_active
            ON discount_codes(active, id)
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS discount_redemptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code_id INTEGER NOT NULL,
                code TEXT NOT NULL,
                telegram_id INTEGER NOT NULL,
                order_id INTEGER NOT NULL,
                original_amount REAL NOT NULL,
                discount_amount REAL NOT NULL,
                final_amount REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'reserved' CHECK (status IN ('reserved', 'used', 'released')),
                reserved_at TEXT NOT NULL,
                used_at TEXT,
                released_at TEXT,
                FOREIGN KEY(code_id) REFERENCES discount_codes(id),
                FOREIGN KEY(order_id) REFERENCES orders(id)
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_discount_redemptions_code_status
            ON discount_redemptions(code_id, status)
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_discount_redemptions_user_code_status
            ON discount_redemptions(telegram_id, code_id, status)
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_discount_redemptions_order
            ON discount_redemptions(order_id)
            """
        )

        # مایگریشن یک‌باره REQUIRED_CHANNEL قدیمی در .env به جدول required_channels
        migrated_channel = connection.execute(
            "SELECT value FROM bot_settings WHERE key = '_mig_required_channel_env_v1'"
        ).fetchone()
        if not migrated_channel:
            env_channel = os.getenv("REQUIRED_CHANNEL", "").strip()
            if env_channel:
                normalized = env_channel if env_channel.startswith("@") else f"@{env_channel}"
                if normalized != "@your_channel_username":
                    now_ts = now_text()
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO required_channels
                            (chat_id, title, invite_link, is_private, active, sort_order, created_at, updated_at)
                        VALUES (?, ?, ?, 0, 1, 100, ?, ?)
                        """,
                        (
                            normalized,
                            normalized.lstrip("@"),
                            f"https://t.me/{normalized.lstrip('@')}",
                            now_ts,
                            now_ts,
                        ),
                    )
            connection.execute(
                """
                INSERT OR REPLACE INTO bot_settings (key, value, updated_at)
                VALUES ('_mig_required_channel_env_v1', '1', ?)
                """,
                (now_text(),),
            )

        # محصولات قدیمیِ موجودی دستی دیگر در فروش قابل استفاده نیستند.
        # رکورد سفارش‌های قبلی حفظ می‌شود؛ فقط محصول و موجودی دستی غیرفعال/پاک می‌شوند.
        connection.execute("UPDATE products SET active = 0 WHERE category_id IS NULL")
        connection.execute("DELETE FROM inventory")

        connection.commit()
    finally:
        connection.close()


# =========================================================
# وضعیت‌های ربات
# =========================================================

class CustomConfigStates(StatesGroup):
    waiting_volume = State()
    waiting_duration = State()


class AdminStates(StatesGroup):
    waiting_panel_type = State()
    waiting_product_name = State()
    waiting_product_days = State()
    waiting_product_volume = State()
    waiting_product_price = State()
    waiting_product_category = State()
    waiting_product_edit_name = State()
    waiting_product_edit_days = State()
    waiting_product_edit_volume = State()
    waiting_product_edit_price = State()
    waiting_product_edit_category = State()

    waiting_stock_product_id = State()
    waiting_stock_configs = State()

    waiting_trial_configs = State()

    waiting_user_search = State()
    waiting_balance_amount = State()
    waiting_broadcast_message = State()
    waiting_tutorial_video = State()
    waiting_new_admin_id = State()
    waiting_remove_admin_id = State()
    waiting_panel_name = State()
    waiting_panel_url = State()
    waiting_panel_subscription_url = State()
    waiting_panel_subscription_update = State()
    waiting_panel_token = State()
    waiting_category_name = State()
    waiting_category_panel = State()
    waiting_category_inbounds = State()
    waiting_trial_category = State()
    waiting_trial_days = State()
    waiting_trial_volume = State()


class UserStates(StatesGroup):
    waiting_payment_proof = State()
    waiting_topup_amount = State()
    waiting_topup_proof = State()
    waiting_trial_category = State()
    waiting_subscription_traffic = State()
    waiting_discount_code = State()


# =========================================================
# کیبوردها
# =========================================================

def trial_available() -> bool:
    """Whether the free-trial button is worth showing.

    Self-contained on purpose: it runs at import time (the default keyboard is
    built here), long before the DB helpers above it are defined. It also
    tolerates a database that has no tables yet.
    """
    try:
        connection = get_db()
        row = connection.execute(
            """
            SELECT ts.active, ts.category_id, c.id
            FROM trial_settings ts
            LEFT JOIN categories c ON c.id = ts.category_id AND c.active = 1
            WHERE ts.id = 1
            """
        ).fetchone()
        connection.close()
    except sqlite3.Error:
        return False
    return bool(row and row["active"] and row["category_id"] and row["id"])


HOME_BUTTONS = {
    "trial": "🎁 تست رایگان",
    "buy": "🛒 خرید اشتراک",
    "subscriptions": "📦 اشتراک‌های من",
    "tutorial": "📚 آموزش اتصال",
    "support": "🆘 پشتیبانی",
    "account": "👤 حساب کاربری",
    "panel-reseller": "🏷 پنل نمایندگی",
}
HOME_DEFAULT_LAYOUT = {"order": list(HOME_BUTTONS), "columns": 2}


def home_layout_rows(layout: dict) -> list[list[str]]:
    """Normalize a saved keyboard layout to explicit two-dimensional rows."""
    valid = set(HOME_BUTTONS)
    rows = layout.get("rows") if isinstance(layout, dict) else None
    if isinstance(rows, list):
        result = []
        seen = set()
        for row in rows:
            if not isinstance(row, list):
                continue
            clean = [key for key in row if key in valid and key not in seen]
            if clean:
                result.append(clean)
                seen.update(clean)
        return result
    order = [key for key in (layout.get("order", []) if isinstance(layout, dict) else []) if key in valid]
    order += [key for key in HOME_BUTTONS if key not in order]
    columns = max(1, min(int((layout or {}).get("columns", 2)), 3))
    return [order[i:i + columns] for i in range(0, len(order), columns)]


def get_home_layout():
    layout = dict(HOME_DEFAULT_LAYOUT)
    try:
        connection = get_db()
        row = connection.execute("SELECT value FROM app_settings WHERE key='home_layout'").fetchone()
        connection.close()
        if row and row["value"]:
            saved = json.loads(row["value"])
            rows = home_layout_rows(saved)
            used = {key for item in rows for key in item}
            rows += [[key] for key in HOME_BUTTONS if key not in used]
            layout = {"rows": rows, "order": [key for item in rows for key in item], "columns": int(saved.get("columns", 2))}
    except (sqlite3.Error, ValueError, TypeError, json.JSONDecodeError):
        pass
    return layout


def get_main_keyboard():
    layout = get_home_layout()
    # The trial button is only offered while a trial can actually be given;
    # pressing it otherwise was a dead end ("existing trial finished").
    visible = {key: text for key, text in HOME_BUTTONS.items() if key != "trial" or trial_available()}
    rows = [
        [KeyboardButton(text=visible[key]) for key in row if key in visible]
        for row in home_layout_rows(layout)
    ]
    rows = [row for row in rows if row]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


main_keyboard = get_main_keyboard()


admin_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="🌐 پنل‌ها"),
            KeyboardButton(text="🛍 محصولات"),
        ],
        [
            KeyboardButton(text="👥 کاربران"),
            KeyboardButton(text="🧪 تست رایگان"),
        ],
        [
            KeyboardButton(text="📢 پیام همگانی"),
            KeyboardButton(text="⚙️ بیشتر"),
        ],
        [
            KeyboardButton(text="🔙 خروج"),
        ],
    ],
    resize_keyboard=True,
)


# Secondary admin actions live one tap away so the main menu stays short.
admin_more_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="🎬 آموزش اتصال"),
            KeyboardButton(text="💾 بک‌آپ"),
        ],
        [
            KeyboardButton(text="🛡 ادمین‌ها"),
            KeyboardButton(text="🧩 چیدمان دکمه‌ها"),
        ],
        [
            KeyboardButton(text="🔙 پنل مدیریت"),
        ],
    ],
    resize_keyboard=True,
)



cancel_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="❌ لغو"),
        ]
    ],
    resize_keyboard=True,
)


FA_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")


def fa_price(price: float) -> str:
    """A price in Persian digits, the only form that cannot drift inside RTL text."""
    return f"{price:,.0f}".translate(FA_DIGITS)


def product_button_label(name: str, price: float, panel: bool = False) -> str:
    """One product line for a Telegram button.

    Button labels are the one place Telegram clients render BiDi inconsistently
    (several ignore \u202b embeddings entirely, which scrambled 'VIP 30 گیگ |
    127,000 تومان' into 'price in the middle of the name'). The label is built
    from direction-sealed segments instead of relying on one control char:

    - RLM first, so first-strong clients pick an RTL base;
    - the name sealed in FSI..PDI: mixed names like 'VIP 30 گیگ' render as one
      unit instead of splitting at the Latin/Persian boundary;
    - the price in Persian digits glued to 'تومان' (Arabic-script digits are
      AN and cannot drift away from the word), also sealed.
    """
    suffix = " | پنلی" if panel else ""
    name_seg = f"\u2067{name}{suffix}\u2069"
    price_seg = f"\u2067{fa_price(price)} تومان\u2069"
    return "\u200f" + name_seg + " | " + price_seg


def reseller_price_note(telegram_id: int, base_price: float) -> str | None:
    """A one-line note shown to resellers at the buy screen; None for others."""
    discount = reseller_discount(telegram_id)
    if not discount:
        return None
    return f"🏷 تخفیف نمایندگی {fa_price(discount)}٪ اعمال شد."


def custom_plan_button_label(plan) -> str:
    """'🧩 <name> | هر گیگ <price> تومان' — sealed for RTL like every button."""
    return f"🧩 {product_button_label(plan['name'], plan['price_per_gb']).replace(' | ', ' | هر گیگ ', 1)}"


def sellable_custom_plans(items) -> list:
    """Plans a customer can actually buy: complete, and not half-configured."""
    return [item for item in items if is_custom_plan(item) and custom_plan_is_complete(item)]


def products_keyboard(user_id: int | None = None):
    buttons = []

    all_items = get_products()
    products = [item for item in all_items if not is_custom_plan(item)]
    plans = sellable_custom_plans(all_items)
    grouped = {}
    for product in products:
        grouped.setdefault(product['category_name'] or 'محصولات دستی', []).append(product)

    show_headers = len(grouped) > 1
    for category_name, category_products in grouped.items():
        if show_headers:
            buttons.append([InlineKeyboardButton(text=f"📁 {category_name}", callback_data="noop")])
        for product in category_products:
            if user_id:
                product = dict(product)
                product["price"] = price_for_user(user_id, product["price"])
            buttons.append([
                InlineKeyboardButton(
                    text=product_button_label(product["name"], product["price"]),
                    callback_data=f"buy:{product['id']}",
                )
            ])

    # کانفیگ‌های دلخواه همیشه ته لیست می‌آیند؛ روی دکمه قیمت هر گیگ می‌آید.
    for plan in plans:
        buttons.append([
            InlineKeyboardButton(
                text=custom_plan_button_label(plan),
                callback_data=f"custom_config:{plan['id']}",
            )
        ])
    buttons.append([InlineKeyboardButton(text="❌ بستن", callback_data="close_message")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def product_management_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ ساخت محصول پنلی", callback_data="product_create")],
        [InlineKeyboardButton(text="✏️ ویرایش Config", callback_data="product_edit_list")],
        [InlineKeyboardButton(text="📊 گزارش محصولات پنلی", callback_data="product_report")],
        [InlineKeyboardButton(text="🗑 غیرفعال‌کردن محصول", callback_data="product_delete_list")],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin_back")],
    ])


def product_delete_keyboard():
    buttons = []
    for product in get_products():
        label = f"🧩 {product['name']} (کانفیگ دلخواه)" if is_custom_plan(product) else product['name']
        buttons.append([InlineKeyboardButton(
            text=f"🗑 {label}", callback_data=f"product_delete:{product['id']}"
        )])
    buttons.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="product_management")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def product_edit_keyboard():
    buttons = []
    for product in get_products():
        if is_custom_plan(product):
            continue  # plans are edited in the web panel (products → ✏️ ویرایش)
        buttons.append([InlineKeyboardButton(
            text=f"✏️ {product['name']}", callback_data=f"product_edit:{product['id']}"
        )])
    buttons.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="product_management")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_products_keyboard():
    buttons = []
    products = get_products()
    for product in products:
        label = product_button_label(product["name"], product["price"], panel=True)
        label = "\u200f🌐 " + label[1:]  # keep the RLM, swap the globe in front
        buttons.append([InlineKeyboardButton(
            text=label, callback_data=f"stock_product:{product['id']}"
        )])
    buttons.append([InlineKeyboardButton(text="❌ بستن", callback_data="close_message")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def payment_keyboard(order_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📤 ارسال رسید پرداخت",
                    callback_data=(
                        f"send_receipt:{order_id}"
                    ),
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ لغو سفارش",
                    callback_data=(
                        f"cancel_order:{order_id}"
                    ),
                )
            ],
        ]
    )


def admin_order_keyboard(order_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ تأیید پرداخت",
                    callback_data=(
                        f"approve_order:{order_id}"
                    ),
                ),
                InlineKeyboardButton(
                    text="❌ رد پرداخت",
                    callback_data=(
                        f"reject_order:{order_id}"
                    ),
                ),
            ]
        ]
    )


USERS_PER_PAGE = 8


def user_management_keyboard(telegram_id: int, page: int = 0):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ افزایش موجودی",
                    callback_data=(
                        f"balance_add:{telegram_id}"
                    ),
                ),
                InlineKeyboardButton(
                    text="➖ کاهش موجودی",
                    callback_data=(
                        f"balance_sub:{telegram_id}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="♻️ ریست اکانت تست",
                    callback_data=(
                        f"reset_trial:{telegram_id}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به لیست",
                    callback_data=f"users_list:{page}",
                ),
                InlineKeyboardButton(
                    text="❌ بستن",
                    callback_data="close_message",
                ),
            ],
        ]
    )


def users_list_keyboard(page: int = 0):
    page_users = get_users(limit=USERS_PER_PAGE, offset=max(0, page) * USERS_PER_PAGE)
    total = count_users()

    buttons = []

    for user in page_users:
        display_name = (
            user["first_name"]
            or (
                "@" + user["username"]
                if user["username"]
                else "بدون نام"
            )
        )

        label = f"{display_name} | {user['telegram_id']}"

        if len(label) > 55:
            label = label[:52] + "…"

        buttons.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=(
                        f"user_view:{user['telegram_id']}:{page}"
                    ),
                )
            ]
        )

    nav_row = []

    if page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="◀️ قبلی",
                callback_data=f"users_list:{page - 1}",
            )
        )

    if (max(0, page) + 1) * USERS_PER_PAGE < total:
        nav_row.append(
            InlineKeyboardButton(
                text="بعدی ▶️",
                callback_data=f"users_list:{page + 1}",
            )
        )

    if nav_row:
        buttons.append(nav_row)

    buttons.append(
        [
            InlineKeyboardButton(
                text="🔍 جستجو با آیدی",
                callback_data="users_search",
            )
        ]
    )

    buttons.append(
        [
            InlineKeyboardButton(
                text="❌ بستن",
                callback_data="close_message",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons), total


def buy_payment_method_keyboard(order_id: int, wallet_ok: bool = True, has_discount: bool = False):
    """Payment options; the wallet button only shows when it can actually pay."""
    rows = []
    if wallet_ok:
        rows.append([
            InlineKeyboardButton(
                text="👛 پرداخت با کیف پول",
                callback_data=(f"pay_wallet:{order_id}"),
            ),
        ])
    for provider in enabled_payment_providers():
        rows.append([
            InlineKeyboardButton(
                text=f"🌐 پرداخت با {provider['title']}",
                callback_data=f"pay_gateway:{provider['key']}:{order_id}",
            ),
        ])
    rows.append([
        InlineKeyboardButton(
            text="💳 پرداخت کارت‌به‌کارت",
            callback_data=(f"pay_card:{order_id}"),
        ),
    ])
    if has_discount:
        rows.append([
            InlineKeyboardButton(
                text="✏️ تغییر کد تخفیف",
                callback_data=f"apply_discount:{order_id}",
            ),
            InlineKeyboardButton(
                text=tr("discount_btn_remove"),
                callback_data=f"remove_discount:{order_id}",
            ),
        ])
    else:
        rows.append([
            InlineKeyboardButton(
                text=tr("discount_btn_apply"),
                callback_data=f"apply_discount:{order_id}",
            ),
        ])
    rows.append([
        InlineKeyboardButton(
            text="➕ شارژ کیف پول",
            callback_data="topup_start",
        ),
    ])
    rows.append([
        InlineKeyboardButton(
            text="❌ لغو سفارش",
            callback_data=(f"cancel_order:{order_id}"),
        ),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_order_keyboard(order_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ تأیید پرداخت",
                    callback_data=(
                        f"approve_order:{order_id}"
                    ),
                ),
                InlineKeyboardButton(
                    text="❌ رد پرداخت",
                    callback_data=(
                        f"reject_order:{order_id}"
                    ),
                ),
            ]
        ]
    )


USERS_PER_PAGE = 8


def user_management_keyboard(telegram_id: int, page: int = 0):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ افزایش موجودی",
                    callback_data=(
                        f"balance_add:{telegram_id}"
                    ),
                ),
                InlineKeyboardButton(
                    text="➖ کاهش موجودی",
                    callback_data=(
                        f"balance_sub:{telegram_id}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="♻️ ریست اکانت تست",
                    callback_data=(
                        f"reset_trial:{telegram_id}"
                    ),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به لیست",
                    callback_data=f"users_list:{page}",
                ),
                InlineKeyboardButton(
                    text="❌ بستن",
                    callback_data="close_message",
                ),
            ],
        ]
    )


def users_list_keyboard(page: int = 0):
    page_users = get_users(limit=USERS_PER_PAGE, offset=max(0, page) * USERS_PER_PAGE)
    total = count_users()

    buttons = []

    for user in page_users:
        display_name = (
            user["first_name"]
            or (
                "@" + user["username"]
                if user["username"]
                else "بدون نام"
            )
        )

        label = f"{display_name} | {user['telegram_id']}"

        if len(label) > 55:
            label = label[:52] + "…"

        buttons.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=(
                        f"user_view:{user['telegram_id']}:{page}"
                    ),
                )
            ]
        )

    nav_row = []

    if page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="◀️ قبلی",
                callback_data=f"users_list:{page - 1}",
            )
        )

    if (max(0, page) + 1) * USERS_PER_PAGE < total:
        nav_row.append(
            InlineKeyboardButton(
                text="بعدی ▶️",
                callback_data=f"users_list:{page + 1}",
            )
        )

    if nav_row:
        buttons.append(nav_row)

    buttons.append(
        [
            InlineKeyboardButton(
                text="🔍 جستجو با آیدی",
                callback_data="users_search",
            )
        ]
    )

    buttons.append(
        [
            InlineKeyboardButton(
                text="❌ بستن",
                callback_data="close_message",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons), total


def account_panel_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ شارژ کیف پول",
                    callback_data="topup_start",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ بستن",
                    callback_data="close_message",
                )
            ],
        ]
    )


def panel_management_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ افزودن پنل", callback_data="xui_panel_add")],
            [InlineKeyboardButton(text="📋 فهرست پنل‌ها و وضعیت سرور", callback_data="xui_panels")],
            [InlineKeyboardButton(text="🗂 مدیریت دسته‌بندی‌ها", callback_data="xui_categories")],
            [InlineKeyboardButton(text="❌ بستن", callback_data="close_message")],
        ]
    )


def xui_panels_keyboard():
    connection = get_db()
    rows = connection.execute("SELECT id, name, active FROM xui_panels ORDER BY id DESC").fetchall()
    connection.close()
    buttons = []
    for row in rows:
        panel_id = int(row["id"])
        buttons.append([InlineKeyboardButton(
            text=f"{row['name']} | 🖥 وضعیت سرور",
            callback_data=f"xui_panel_view:{panel_id}"
        )])
        buttons.append([InlineKeyboardButton(
            text=f"🗑 حذف {row['name']}", callback_data=f"xui_panel_delete:{panel_id}"
        )])
    buttons.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="xui_management")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def xui_panel_options_keyboard(panel_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 تغییر لینک Subscription", callback_data=f"xui_panel_suburl:{panel_id}")],
        [InlineKeyboardButton(text="🗑 حذف این پنل", callback_data=f"xui_panel_delete:{panel_id}")],
        [InlineKeyboardButton(text="🔙 بازگشت", callback_data="xui_panels")],
    ])


def xui_categories_keyboard():
    connection = get_db()
    rows = connection.execute(
        """
        SELECT categories.id, categories.name, xui_panels.name AS panel_name
        FROM categories LEFT JOIN xui_panels ON xui_panels.id = categories.panel_id
        WHERE categories.active = 1 ORDER BY categories.id DESC
        """
    ).fetchall()
    connection.close()
    buttons = []
    for row in rows:
        buttons.append([InlineKeyboardButton(
            text=f"{row['name']} ← {row['panel_name'] or 'بدون پنل'}",
            callback_data=f"xui_category_view:{row['id']}"
        )])
        buttons.append([InlineKeyboardButton(
            text=f"🗑 حذف دسته «{row['name']}»", callback_data=f"xui_category_delete:{row['id']}"
        )])
    buttons.append([InlineKeyboardButton(text="➕ افزودن دسته‌بندی", callback_data="xui_category_add")])
    buttons.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data="xui_management")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def xui_panel_select_keyboard():
    connection = get_db()
    rows = connection.execute("SELECT id, name FROM xui_panels WHERE active = 1 ORDER BY name").fetchall()
    connection.close()
    buttons = [[InlineKeyboardButton(text=row["name"], callback_data=f"xui_category_panel:{row['id']}")] for row in rows]
    buttons.append([InlineKeyboardButton(text="❌ بستن", callback_data="close_message")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def xui_inbounds_keyboard(inbounds: list[dict], selected: list[int] | None = None):
    selected = selected or []
    buttons = []
    for item in inbounds:
        icon = "✅" if item["id"] in selected else "⭕️"
        detail = "" if item.get("protocol") == "group" else f" | {item['protocol']}:{item['port']}"
        label = f"{icon} {item['remark']}{detail}"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"xui_inbound_toggle:{item['id']}")])
    buttons.append([InlineKeyboardButton(text="💾 ذخیره دسته‌بندی", callback_data="xui_category_save")])
    buttons.append([InlineKeyboardButton(text="❌ بستن", callback_data="close_message")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def topup_payment_keyboard(topup_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📤 ارسال رسید پرداخت",
                    callback_data=(
                        f"send_topup_receipt:{topup_id}"
                    ),
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ لغو درخواست",
                    callback_data=(
                        f"cancel_topup:{topup_id}"
                    ),
                )
            ],
        ]
    )


def admin_topup_keyboard(topup_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ تأیید شارژ",
                    callback_data=(
                        f"approve_topup:{topup_id}"
                    ),
                ),
                InlineKeyboardButton(
                    text="❌ رد شارژ",
                    callback_data=(
                        f"reject_topup:{topup_id}"
                    ),
                ),
            ]
        ]
    )


def tutorial_os_keyboard():
    buttons = []

    for os_key, os_data in TUTORIAL_STRUCTURE.items():
        buttons.append(
            [
                InlineKeyboardButton(
                    text=os_data["label"],
                    callback_data=f"tut_os:{os_key}",
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                text="❌ بستن",
                callback_data="close_message",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def tutorial_client_keyboard(os_key: str):
    os_data = TUTORIAL_STRUCTURE.get(os_key)

    buttons = []

    if os_data:
        for client_key, client_label in os_data["clients"].items():
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=client_label,
                        callback_data=(
                            f"tut_client:{os_key}:{client_key}"
                        ),
                    )
                ]
            )

    buttons.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت",
                callback_data="tut_back_os",
            ),
            InlineKeyboardButton(
                text="❌ بستن",
                callback_data="close_message",
            ),
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_tutorial_os_keyboard():
    buttons = []

    for os_key, os_data in TUTORIAL_STRUCTURE.items():
        buttons.append(
            [
                InlineKeyboardButton(
                    text=os_data["label"],
                    callback_data=f"admin_tut_os:{os_key}",
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                text="❌ بستن",
                callback_data="close_message",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_tutorial_client_keyboard(os_key: str):
    os_data = TUTORIAL_STRUCTURE.get(os_key)

    buttons = []

    if os_data:
        videos = get_all_tutorial_videos()

        for client_key, client_label in os_data["clients"].items():
            has_video = (os_key, client_key) in videos

            status_icon = "✅" if has_video else "⭕️"

            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"{status_icon} {client_label}",
                        callback_data=(
                            f"admin_tut_client:{os_key}:{client_key}"
                        ),
                    )
                ]
            )

    buttons.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت",
                callback_data="admin_tut_back_os",
            ),
            InlineKeyboardButton(
                text="❌ بستن",
                callback_data="close_message",
            ),
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_management_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ افزودن ادمین",
                    callback_data="admin_add_start",
                )
            ],
            [
                InlineKeyboardButton(
                    text="➖ حذف ادمین",
                    callback_data="admin_remove_start",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ بستن",
                    callback_data="close_message",
                )
            ],
        ]
    )


# =========================================================
# دیتابیس کاربران
# =========================================================

def get_users(limit: int | None = None, offset: int = 0):
    connection = get_db()
    query = "SELECT * FROM users ORDER BY id DESC"
    params: list = []
    if limit is not None:
        query += " LIMIT ? OFFSET ?"
        params = [int(limit), int(offset)]
    users = connection.execute(query, params).fetchall()
    connection.close()
    return users


def count_users() -> int:
    connection = get_db()
    try:
        return connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        connection.close()


def get_user(telegram_id: int):
    connection = get_db()

    user = connection.execute(
        """
        SELECT *
        FROM users
        WHERE telegram_id = ?
        """,
        (telegram_id,),
    ).fetchone()

    connection.close()
    return user


def get_user_order_count(telegram_id: int) -> int:
    connection = get_db()

    count = connection.execute(
        """
        SELECT COUNT(*)
        FROM orders
        WHERE telegram_id = ?
        """,
        (telegram_id,),
    ).fetchone()[0]

    connection.close()
    return count


def get_user_approved_orders(telegram_id: int):
    connection = get_db()

    orders = connection.execute(
        """
        SELECT
            orders.*,
            products.name AS product_name,
            products.duration_days,
            products.volume_gb,
            products.category_id,
            xui_panels.base_url,
            xui_panels.api_token,
            xui_panels.subscription_url,
            categories.inbound_ids
        FROM orders
        JOIN products ON products.id = orders.product_id
        LEFT JOIN categories ON categories.id = products.category_id
        LEFT JOIN xui_panels ON xui_panels.id = categories.panel_id
        WHERE orders.telegram_id = ?
        AND orders.status = 'approved'
        ORDER BY orders.id DESC
        """,
        (telegram_id,),
    ).fetchall()

    connection.close()
    return orders


def get_bot_setting(key: str, default: str = "") -> str:
    connection = get_db()
    try:
        try:
            row = connection.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
        except sqlite3.OperationalError:
            # The table is created by init_database; before that only env defaults exist.
            return default
    finally:
        connection.close()
    return row["value"] if row else default


def set_bot_setting(key: str, value: str) -> None:
    connection = get_db()
    try:
        connection.execute(
            "INSERT INTO bot_settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now_text()),
        )
        connection.commit()
    finally:
        connection.close()


RESELLER_PANEL_DEFAULT = (
    "🏷 <b>پنل نمایندگی</b>\n\n"
    "با خرید پنل نمایندگی می‌توانی با تخفیف ویژه کانفیگ بفروشی.\n"
    "برای شروع با پشتیبانی در تماس باش:"
)


def reseller_panel_text() -> str:
    """The reseller-panel message body; the admin customises it in the panel."""
    return get_bot_setting("reseller_panel_text", RESELLER_PANEL_DEFAULT)


def add_reseller(telegram_id: int, discount_percent: int, note: str | None = None) -> int | None:
    """Mark a user as a reseller with a percent discount (groundwork)."""
    connection = get_db()
    try:
        cursor = connection.execute(
            """
            INSERT INTO resellers (telegram_id, discount_percent, note, active, created_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET discount_percent=excluded.discount_percent,
                note=excluded.note, active=1
            """,
            (telegram_id, max(0, min(100, int(discount_percent))), note, now_text()),
        )
        connection.commit()
        return cursor.lastrowid
    finally:
        connection.close()


def reseller_discount(telegram_id: int) -> int:
    connection = get_db()
    try:
        row = connection.execute(
            "SELECT discount_percent FROM resellers WHERE telegram_id = ? AND active = 1",
            (telegram_id,),
        ).fetchone()
    finally:
        connection.close()
    return int(row[0]) if row else 0


def price_for_user(telegram_id: int, base_price: float) -> float:
    """The price a specific user pays; resellers get their discount."""
    discount = reseller_discount(telegram_id)
    if not discount:
        return float(base_price)
    return round(float(base_price) * (100 - discount) / 100)


def enabled_payment_providers() -> list[dict]:
    """Extra payment gateways (crypto etc.); card is built in and always last."""
    connection = get_db()
    try:
        rows = connection.execute(
            "SELECT key, title, config_json FROM payment_providers WHERE enabled = 1 ORDER BY id"
        ).fetchall()
    finally:
        connection.close()
    return [{"key": row["key"], "title": row["title"], "config": json.loads(row["config_json"] or "{}")} for row in rows]


def available_payment_methods(builtin_card: bool = True) -> list[str]:
    methods = [p["key"] for p in enabled_payment_providers()]
    if builtin_card:
        methods.append("card")
    return methods


# --- درگاه‌های پرداخت: دموی NowPayments (کریپتو) -----------------------------------
# الگو بر اساس مستندات درگاه: ساخت invoice با مبلغ/ارز/order_id و آدرس callback،
# سپس استعلام وضعیت (waiting → confirming → finished) و تأیید IPN با
# HMAC-SHA512 روی بدنه‌ی مرتب‌شده. چیز قیمتی هاردکد نیست؛ نرخ تبدیل تومان→دلار
# برای دمو ثابت است و بعداً از تنظیمات provider خوانده می‌شود.
DEMO_TOMAN_PER_USD = 700_000


class NowPaymentsDemoProvider:
    """Demo crypto-gateway adapter. Runs only against an enabled provider row."""

    def __init__(self, config: dict, transport: httpx.AsyncBaseTransport | None = None):
        self.config = dict(config)
        self.base_url = (config.get("base_url") or "https://api.nowpayments.io/v1").rstrip("/")
        self.api_key = config.get("api_key") or ""
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            headers={"x-api-key": self.api_key},
            timeout=20.0,
            transport=self._transport,
        )

    async def create_invoice(self, amount_toman: float, order_id: str, callback_url: str | None = None) -> dict:
        price_amount = round(float(amount_toman) / DEMO_TOMAN_PER_USD, 2)
        payload = {
            "price_amount": price_amount,
            "price_currency": self.config.get("price_currency", "usd"),
            "order_id": order_id,
        }
        if callback_url:
            payload["ipn_callback_url"] = callback_url
        async with self._client() as client:
            response = await client.post("/invoice", json=payload)
            response.raise_for_status()
            data = response.json()
        return {
            "provider_key": "nowpayments",
            "id": data.get("id") or data.get("payment_id"),
            "invoice_url": data.get("invoice_url") or data.get("pay_url"),
            "amount": price_amount,
            "currency": payload["price_currency"],
        }

    async def check_status(self, payment_id: str) -> str:
        async with self._client() as client:
            response = await client.get(f"/payment/{payment_id}")
            response.raise_for_status()
        return response.json().get("payment_status", "unknown")


def nowpayments_verify_ipn(body: dict, signature: str | None, ipn_secret: str) -> bool:
    """Verify an IPN callback: HMAC-SHA512 over the sorted JSON body.

    Handlers must stay idempotent: the gateway may deliver the same event
    twice and only 'finished' should credit a wallet, once.
    """
    if not signature or not ipn_secret:
        return False
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    expected = hmac.new(ipn_secret.encode(), payload, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature)


def adjust_balance(
    telegram_id: int,
    amount: float,
    tx_type: str,
    admin_id: int | None = None,
    note: str | None = None,
):
    """
    amount مثبت = افزایش، amount منفی = کاهش.
    برای جلوگیری از منفی‌شدن موجودی هنگام کاهش یا خرید، در یک
    تراکنش امن بررسی و اعمال می‌شود.
    """

    connection = get_db()

    try:
        connection.execute("BEGIN IMMEDIATE")

        user = connection.execute(
            """
            SELECT *
            FROM users
            WHERE telegram_id = ?
            """,
            (telegram_id,),
        ).fetchone()

        if user is None:
            connection.rollback()

            return {
                "success": False,
                "message": "کاربر پیدا نشد.",
            }

        new_balance = float(user["balance"]) + amount

        if new_balance < 0:
            connection.rollback()

            return {
                "success": False,
                "message": "موجودی کافی نیست.",
            }

        connection.execute(
            """
            UPDATE users
            SET balance = ?, updated_at = ?
            WHERE telegram_id = ?
            """,
            (
                new_balance,
                now_text(),
                telegram_id,
            ),
        )

        connection.execute(
            """
            INSERT INTO wallet_transactions (
                telegram_id,
                amount,
                type,
                note,
                admin_id,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                telegram_id,
                amount,
                tx_type,
                note,
                admin_id,
                now_text(),
            ),
        )

        connection.commit()

        return {
            "success": True,
            "new_balance": new_balance,
        }

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


# =========================================================
# دیتابیس محصولات
# =========================================================

NUMBER_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def parse_number(text: str | None) -> float | None:
    """A number typed by a customer: Persian or Arabic digits, '.' '٫' '/' or ',' as the decimal mark."""
    raw = (text or "").strip().translate(NUMBER_DIGITS).replace(" ", "").replace("٬", "").replace("٫", ".").replace("/", ".")
    if not raw:
        return None
    if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", raw):
        raw = raw.replace(",", "")  # 1,000
    else:
        raw = raw.replace(",", ".")
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def fa_number(value) -> str:
    """5 -> ۵, 2.5 -> ۲/۵ (no trailing zeros)."""
    number = float(value)
    text = f"{number:,.0f}" if number == int(number) else f"{number:,.2f}".rstrip("0").rstrip(".")
    return text.translate(FA_DIGITS).replace(".", "/")


def is_custom_plan(product) -> bool:
    """True for a 'کانفیگ دلخواه' row: the customer picks its size and duration."""
    try:
        return product["kind"] == "custom"
    except (KeyError, IndexError, TypeError):
        return False


def _plan_number(value, label: str, *, integer: bool = False, allow_empty: bool = False):
    """One number from the plan form: Persian digits, '/٫' decimals; None when empty."""
    if isinstance(value, str):
        value = value.translate(NUMBER_DIGITS).replace("٫", ".").replace("٬", "").strip()
    if value is None or value == "":
        if allow_empty:
            return None
        raise ValueError(f"{label} را وارد کن.")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} باید عدد باشد.") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} باید عدد باشد.")
    if integer and number != int(number):
        raise ValueError(f"{label} باید عدد صحیح باشد.")
    return int(number) if integer else number


def _plan_values(
    name, category_id, min_volume_gb, max_volume_gb, max_days, price_per_gb, discount_percent,
) -> tuple:
    """Validated custom-plan fields, or ValueError with a message the admin can act on."""
    name = (name or "").strip()
    if not name:
        raise ValueError("نام کانفیگ دلخواه را بنویس.")
    try:
        category_id = int(str(category_id).strip())
    except (TypeError, ValueError):
        raise ValueError("دسته‌بندی را انتخاب کن.") from None
    min_volume = _plan_number(min_volume_gb, "حداقل حجم")
    max_volume = _plan_number(max_volume_gb, "حداکثر حجم")
    days = _plan_number(max_days, "حداکثر روز", integer=True)
    per_gb = _plan_number(price_per_gb, "قیمت هر گیگ")
    discount = _plan_number(discount_percent, "درصد تخفیف", allow_empty=True) or 0
    if min_volume <= 0:
        raise ValueError("حداقل حجم باید بزرگ‌تر از صفر باشد.")
    if max_volume < min_volume:
        raise ValueError("حداکثر حجم نمی‌تواند کمتر از حداقل حجم باشد.")
    if days < 1:
        raise ValueError("حداکثر روز باید دست‌کم ۱ باشد.")
    if per_gb <= 0:
        raise ValueError("قیمت هر گیگ باید بزرگ‌تر از صفر باشد.")
    if not 0 <= discount <= 100:
        raise ValueError("درصد تخفیف باید بین ۰ تا ۱۰۰ باشد.")
    # The discount repeats for every extra 30 days; over a long enough maximum
    # it would reach or pass 100% and the plan would be sold for nothing.
    steps = _plan_discount_steps(days)
    if steps and steps * discount >= 100:
        raise ValueError("با این حداکثر روز، تخفیف جمع می‌شود و قیمت را صفر می‌کند؛ درصد را کم کن یا حداکثر روز را پایین بیاور.")
    return name, category_id, round(min_volume, 2), round(max_volume, 2), days, round(per_gb), round(discount, 2)


def _plan_category_is_usable(connection, category_id: int) -> bool:
    category = connection.execute(
        "SELECT categories.* FROM categories JOIN xui_panels ON xui_panels.id = categories.panel_id "
        "WHERE categories.id = ? AND categories.active = 1 AND xui_panels.active = 1",
        (category_id,),
    ).fetchone()
    return category is not None and bool(category_inbound_ids(category))


PLAN_COLUMNS = "name, duration_days, volume_gb, price, category_id, created_at, kind, price_per_gb, max_volume_gb, max_days, extra_30d_discount_percent"


def create_custom_plan(
    name: str,
    category_id,
    min_volume_gb,
    max_volume_gb,
    max_days,
    price_per_gb,
    discount_percent=None,
) -> int:
    """Add a 'کانفیگ دلخواه' item: the customer picks a size and a duration.

    Minimum duration is always one day, so duration_days is stored as 1 and
    `price` as the smallest package (min volume × price per GB) for displays
    that expect a price on every row.
    """
    name, category_id, min_volume, max_volume, days, per_gb, discount = _plan_values(
        name, category_id, min_volume_gb, max_volume_gb, max_days, price_per_gb, discount_percent,
    )
    connection = get_db()
    try:
        if not _plan_category_is_usable(connection, category_id):
            raise ValueError("دسته‌بندی انتخاب‌شده فعال نیست یا inbound ندارد.")
        try:
            cursor = connection.execute(
                f"""
                INSERT INTO products ({PLAN_COLUMNS})
                VALUES (?, 1, ?, ?, ?, ?, 'custom', ?, ?, ?, ?)
                """,
                (name, min_volume, custom_plan_price(min_volume, per_gb, 1, discount), category_id, now_text(),
                 per_gb, max_volume, days, discount),
            )
            connection.commit()
        except sqlite3.IntegrityError:
            raise ValueError("این نام قبلاً برای محصول یا کانفیگ دیگری استفاده شده است.") from None
        return int(cursor.lastrowid)
    finally:
        connection.close()


def update_custom_plan(
    product_id: int,
    name: str,
    category_id,
    min_volume_gb,
    max_volume_gb,
    max_days,
    price_per_gb,
    discount_percent=None,
) -> bool:
    """Edit a custom plan; past orders keep their own snapshot."""
    name, category_id, min_volume, max_volume, days, per_gb, discount = _plan_values(
        name, category_id, min_volume_gb, max_volume_gb, max_days, price_per_gb, discount_percent,
    )
    connection = get_db()
    try:
        if not _plan_category_is_usable(connection, category_id):
            raise ValueError("دسته‌بندی انتخاب‌شده فعال نیست یا inbound ندارد.")
        try:
            cursor = connection.execute(
                """
                UPDATE products
                SET name = ?, duration_days = 1, volume_gb = ?, price = ?, category_id = ?,
                    price_per_gb = ?, max_volume_gb = ?, max_days = ?, extra_30d_discount_percent = ?
                WHERE id = ? AND active = 1 AND kind = 'custom'
                """,
                (name, min_volume, custom_plan_price(min_volume, per_gb, 1, discount), category_id,
                 per_gb, max_volume, days, discount, product_id),
            )
            connection.commit()
        except sqlite3.IntegrityError:
            raise ValueError("این نام قبلاً برای محصول یا کانفیگ دیگری استفاده شده است.") from None
        return cursor.rowcount > 0
    finally:
        connection.close()


def custom_plan_is_complete(plan) -> bool:
    """False for a plan saved under an older model that lacks the new limits."""
    if not is_custom_plan(plan):
        return False
    try:
        return plan["max_volume_gb"] is not None and plan["max_days"] is not None and plan["price_per_gb"] is not None
    except (KeyError, IndexError):
        return False


def _plan_discount_steps(duration_days: int) -> int:
    """How many 30-day steps lie beyond the first 30 days."""
    return max(0, (int(duration_days) - 1) // 30)


def custom_plan_price(volume_gb, price_per_gb, duration_days, discount_percent=0) -> float:
    """volume × price per GB, minus the percent once per 30 days beyond the first.

    30 days pays the full amount, 31-60 one discount, 61-90 two, and so on.
    """
    total = float(volume_gb) * float(price_per_gb)
    discount = float(discount_percent or 0)
    return float(round(total * (1 - min(100.0, _plan_discount_steps(duration_days) * discount) / 100)))


def custom_plan_quote(plan, volume_gb, duration_days) -> dict:
    """The price and its parts, for screens that show how it was reached."""
    if not custom_plan_is_complete(plan):
        raise ValueError("این کانفیگ دلخواه هنوز کامل تنظیم نشده است.")
    volume = _plan_number(volume_gb, "حجم")
    days = _plan_number(duration_days, "مدت", integer=True)
    min_volume, max_volume = float(plan["volume_gb"]), float(plan["max_volume_gb"])
    if not min_volume <= volume <= max_volume:
        raise ValueError("حجم خارج از بازه‌ی این کانفیگ است.")
    if not 1 <= days <= int(plan["max_days"]):
        raise ValueError("مدت خارج از بازه‌ی این کانفیگ است.")
    per_gb = float(plan["price_per_gb"])
    discount = float(plan["extra_30d_discount_percent"] or 0)
    volume_price = round(volume * per_gb)
    # The discount is taken from the same rounded base the customer is shown, so
    # 'volume price − discount' always equals the amount on screen.
    price = custom_plan_price(volume_price, 1, days, discount)
    return {
        "volume_price": volume_price,
        "discount_percent": discount,
        "discount_amount": volume_price - price,
        "price": price,
    }


def custom_config_price(plan, volume_gb, duration_days) -> float:
    """What a custom plan costs for a chosen size and duration."""
    return float(custom_plan_quote(plan, volume_gb, duration_days)["price"])


def create_product(
    name: str,
    duration_days: int,
    volume_gb: float,
    price: float,
    category_id: int | None = None,
    sort_order: int = 100,
):
    if category_id is None:
        return None
    connection = get_db()

    try:
        category = connection.execute("SELECT id FROM categories WHERE id=? AND active=1", (category_id,)).fetchone()
        panel = connection.execute("SELECT p.id FROM xui_panels p JOIN categories c ON c.panel_id=p.id WHERE c.id=? AND p.active=1", (category_id,)).fetchone()
        if category is None or panel is None:
            connection.close()
            return None
        cursor = connection.execute(
            """
            INSERT INTO products (
                name,
                name_key,
                sort_order,
                duration_days,
                volume_gb,
                price,
                category_id,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                name,
                max(0, int(sort_order)),
                duration_days,
                volume_gb,
                price,
                category_id,
                now_text(),
            ),
        )

        connection.commit()
        product_id = cursor.lastrowid

    except sqlite3.IntegrityError:
        connection.close()
        return None

    connection.close()
    return product_id


def set_product_sort_order(product_id: int, value) -> None:
    """Where the product sits in the buy list: smaller = higher. Rejected values
    raise, so a bad form field can never silently rewrite the whole list."""
    try:
        order = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("ترتیب نمایش باید یک عدد باشد.")
    connection = get_db()
    try:
        cursor = connection.execute("UPDATE products SET sort_order=? WHERE id=?", (order, product_id))
        connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("چنین محصولی وجود ندارد.")
    finally:
        connection.close()


def update_product(
    product_id: int,
    name: str,
    duration_days: int,
    volume_gb: float,
    price: float,
    category_id: int,
    sort_order: int | None = None,
) -> bool:
    """Update a panel-backed product without touching historical orders."""
    name = (name or "").strip()
    try:
        duration_days = int(duration_days)
        volume_gb = float(volume_gb)
        price = float(price)
        category_id = int(category_id)
    except (TypeError, ValueError):
        return False
    if not name or duration_days <= 0 or volume_gb <= 0 or price < 0:
        return False

    connection = get_db()
    try:
        target = connection.execute("SELECT kind FROM products WHERE id = ?", (product_id,)).fetchone()
        if target is None or target["kind"] != "product":
            return False  # custom plans are edited through update_custom_plan
        category = connection.execute(
            "SELECT id FROM categories WHERE id=? AND active=1",
            (category_id,),
        ).fetchone()
        panel = connection.execute(
            "SELECT p.id FROM xui_panels p JOIN categories c ON c.panel_id=p.id "
            "WHERE c.id=? AND p.active=1",
            (category_id,),
        ).fetchone()
        if category is None or panel is None:
            return False
        cursor = connection.execute(
            """UPDATE products
               SET name=?, name_key=?, duration_days=?, volume_gb=?, price=?, category_id=?, sort_order=?
               WHERE id=? AND active=1""",
            (name, name, duration_days, volume_gb, price, category_id, sort_order if sort_order is not None else 100, product_id),
        )
        connection.commit()
        return cursor.rowcount > 0
    except sqlite3.IntegrityError:
        connection.rollback()
        return False
    finally:
        connection.close()


def get_products():
    connection = get_db()
    ensure_product_columns(connection)

    products = connection.execute(
        """
        SELECT products.*, categories.name AS category_name,
               categories.panel_id, categories.inbound_ids,
               xui_panels.base_url, xui_panels.api_token, xui_panels.panel_type,
               xui_panels.subscription_url
        FROM products
        LEFT JOIN categories ON categories.id = products.category_id
        LEFT JOIN xui_panels ON xui_panels.id = categories.panel_id
        WHERE products.active = 1
          AND categories.active = 1
          AND xui_panels.active = 1
        ORDER BY products.sort_order ASC, products.id DESC
        """
    ).fetchall()

    connection.close()
    return products


def get_product(product_id: int):
    connection = get_db()

    product = connection.execute(
        """
        SELECT products.*, categories.name AS category_name,
               categories.panel_id, categories.inbound_ids,
               xui_panels.base_url, xui_panels.api_token, xui_panels.panel_type,
               xui_panels.subscription_url
        FROM products
        LEFT JOIN categories ON categories.id = products.category_id
        LEFT JOIN xui_panels ON xui_panels.id = categories.panel_id
        WHERE products.id = ?
        AND products.active = 1
        AND categories.active = 1
        AND xui_panels.active = 1
        """,
        (product_id,),
    ).fetchone()

    connection.close()
    return product


def get_all_xui_panels(active_only: bool = False):
    connection = get_db()
    query = "SELECT * FROM xui_panels"
    if active_only:
        query += " WHERE active = 1"
    query += " ORDER BY id DESC"
    rows = connection.execute(query).fetchall()
    connection.close()
    return rows


def get_xui_panel(panel_id: int):
    connection = get_db()
    row = connection.execute("SELECT * FROM xui_panels WHERE id = ?", (panel_id,)).fetchone()
    connection.close()
    return row


def create_xui_panel(name: str, base_url: str, api_token: str, subscription_url: str | None = None, panel_type: str = "xui"):
    """Add a panel of either type; used by the web form and the Telegram flow."""
    panel_type = (panel_type or "xui").strip().lower()
    if panel_type not in PANEL_TYPES:
        raise ValueError("unsupported panel type")
    connection = get_db()
    try:
        cursor = connection.execute(
            "INSERT INTO xui_panels (name, base_url, api_token, subscription_url, created_at, panel_type) VALUES (?, ?, ?, ?, ?, ?)",
            (name.strip(), normalize_xui_base_url(base_url), api_token.strip(), (subscription_url or '').strip() or None, now_text(), panel_type),
        )
        connection.commit()
        return cursor.lastrowid
    except sqlite3.IntegrityError:
        return None
    finally:
        connection.close()


def update_xui_panel_subscription_url(panel_id: int, subscription_url: str) -> bool:
    connection = get_db()
    cursor = connection.execute(
        "UPDATE xui_panels SET subscription_url = ? WHERE id = ?",
        (subscription_url.strip(), panel_id),
    )
    connection.commit()
    connection.close()
    return cursor.rowcount > 0


def get_all_categories(active_only: bool = False):
    connection = get_db()
    query = "SELECT * FROM categories"
    if active_only:
        query += " WHERE active = 1"
    query += " ORDER BY id DESC"
    rows = connection.execute(query).fetchall()
    connection.close()
    return rows


def get_category(category_id: int):
    connection = get_db()
    row = connection.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
    connection.close()
    return row


def create_category(name: str, panel_id: int, inbound_ids: list[int]):
    name = (name or "").strip()
    try:
        normalized_inbounds = sorted({int(value) for value in (inbound_ids or [])})
    except (TypeError, ValueError):
        return None
    if not name or not normalized_inbounds:
        return None

    connection = get_db()
    try:
        panel = connection.execute(
            "SELECT id FROM xui_panels WHERE id = ? AND active = 1",
            (panel_id,),
        ).fetchone()
        if panel is None:
            return None
        cursor = connection.execute(
            """
            INSERT INTO categories (name, panel_id, inbound_ids, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (name, panel_id, json.dumps(normalized_inbounds), now_text()),
        )
        connection.commit()
        return cursor.lastrowid
    except sqlite3.IntegrityError:
        return None
    finally:
        connection.close()


def category_inbound_ids(category) -> list[int]:
    try:
        values = json.loads(category["inbound_ids"] or "[]")
        return [int(value) for value in values]
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def delete_category(category_id: int) -> tuple[bool, str]:
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        category = connection.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()
        if category is None:
            connection.rollback()
            return False, "دسته‌بندی پیدا نشد."
        product_count = connection.execute(
            "SELECT COUNT(*) FROM products WHERE category_id = ? AND active = 1",
            (category_id,),
        ).fetchone()[0]
        if product_count:
            connection.rollback()
            return False, "این دسته‌بندی به محصول فعال متصل است؛ ابتدا محصول را حذف یا به دسته‌بندی دیگری منتقل کن."
        connection.execute("DELETE FROM categories WHERE id = ?", (category_id,))
        connection.commit()
        return True, f"دسته‌بندی «{category['name']}» حذف شد."
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_category_with_panel(category_id: int):
    connection = get_db()
    row = connection.execute(
        """
        SELECT categories.*, xui_panels.base_url, xui_panels.api_token, xui_panels.panel_type,
               xui_panels.subscription_url AS panel_subscription_url,
               (SELECT subscription_template FROM xui_panel_settings
                WHERE panel_id = xui_panels.id) AS subscription_template,
               xui_panels.name AS panel_name
        FROM categories JOIN xui_panels ON xui_panels.id = categories.panel_id
        WHERE categories.id = ? AND categories.active = 1 AND xui_panels.active = 1
        """,
        (category_id,),
    ).fetchone()
    connection.close()
    return row

# =========================================================
# دیتابیس موجودی
# =========================================================

def get_stock(product_id: int) -> int:
    connection = get_db()

    product = connection.execute(
        "SELECT category_id FROM products WHERE id = ?",
        (product_id,),
    ).fetchone()

    if product and product["category_id"] is not None:
        connection.close()
        return 1

    count = connection.execute(
        """
        SELECT COUNT(*)
        FROM inventory
        WHERE product_id = ?
        AND status = 'available'
        """,
        (product_id,),
    ).fetchone()[0]

    connection.close()
    return count


def add_configs(
    product_id: int,
    configs: list[str],
):
    connection = get_db()

    added = 0
    duplicate = 0

    for config in configs:
        config = config.strip()

        if not config:
            continue

        try:
            connection.execute(
                """
                INSERT INTO inventory (
                    config,
                    product_id,
                    status,
                    added_at
                )
                VALUES (?, ?, 'available', ?)
                """,
                (
                    config,
                    product_id,
                    now_text(),
                ),
            )

            added += 1

        except sqlite3.IntegrityError:
            duplicate += 1

    connection.commit()
    connection.close()

    return added, duplicate


# =========================================================
# دیتابیس موجودی تست رایگان
# =========================================================

def get_trial_stock() -> int:
    connection = get_db()
    setting = connection.execute(
        "SELECT * FROM trial_settings WHERE id = 1"
    ).fetchone()
    if setting and setting["category_id"] and setting["active"]:
        category = connection.execute(
            "SELECT id FROM categories WHERE id = ? AND active = 1",
            (setting["category_id"],),
        ).fetchone()
        connection.close()
        return 1 if category else 0

    connection.close()
    return 0


def add_trial_configs(configs: list[str]):
    connection = get_db()

    added = 0
    duplicate = 0

    for config in configs:
        config = config.strip()

        if not config:
            continue

        try:
            connection.execute(
                """
                INSERT INTO trial_inventory (
                    config,
                    status,
                    added_at
                )
                VALUES (?, 'available', ?)
                """,
                (
                    config,
                    now_text(),
                ),
            )

            added += 1

        except sqlite3.IntegrityError:
            duplicate += 1

    connection.commit()
    connection.close()

    return added, duplicate


def has_claimed_trial(telegram_id: int) -> bool:
    connection = get_db()

    row = connection.execute(
        """
        SELECT id
        FROM trial_claims
        WHERE telegram_id = ?
        """,
        (telegram_id,),
    ).fetchone()

    connection.close()
    return row is not None


def get_user_trial_claim(telegram_id: int):
    connection = get_db()

    row = connection.execute(
        """
        SELECT *
        FROM trial_claims
        WHERE telegram_id = ?
        """,
        (telegram_id,),
    ).fetchone()

    connection.close()
    return row


# =========================================================
# دیتابیس ویدیوهای آموزش اتصال
# =========================================================

def get_tutorial_video(os_key: str, client_key: str):
    connection = get_db()

    row = connection.execute(
        """
        SELECT *
        FROM tutorial_videos
        WHERE os_key = ?
        AND client_key = ?
        """,
        (os_key, client_key),
    ).fetchone()

    connection.close()
    return row


def set_tutorial_video(
    os_key: str,
    client_key: str,
    chat_id: str,
    message_id: int,
):
    connection = get_db()

    connection.execute(
        """
        INSERT INTO tutorial_videos (
            os_key,
            client_key,
            chat_id,
            message_id,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(os_key, client_key)
        DO UPDATE SET
            chat_id = excluded.chat_id,
            message_id = excluded.message_id,
            updated_at = excluded.updated_at
        """,
        (
            os_key,
            client_key,
            chat_id,
            message_id,
            now_text(),
        ),
    )

    connection.commit()
    connection.close()


def get_all_tutorial_videos():
    connection = get_db()

    rows = connection.execute(
        """
        SELECT *
        FROM tutorial_videos
        """
    ).fetchall()

    connection.close()

    return {
        (row["os_key"], row["client_key"]): row
        for row in rows
    }


def get_trial_settings():
    connection = get_db()
    row = connection.execute("SELECT * FROM trial_settings WHERE id = 1").fetchone()
    connection.close()
    return row


async def create_xui_subscription(category, email: str, days: int, volume_gb: float, telegram_id: int | None = None) -> dict:
    """Create a trial subscription on the panel.

    This is awaited from the Telegram handler. It used to call asyncio.run()
    from inside the already-running event loop, which raised a RuntimeError
    and made the free trial fail for every user.
    """
    provisioned = await provision_xui_subscription(dict(category), email, days, volume_gb, telegram_id or 0)
    subscription_url = provisioned["subscription_url"]
    return {"success": True, "config": subscription_url, "links": [subscription_url], "sub_id": provisioned["sub_id"], "subscription_url": subscription_url, "email": provisioned["email"]}


def _extract_subscription_data(context: dict, added: dict, client_data: dict | None = None) -> tuple[str | None, str | None]:
    sub_id = parse_xui_sub_id(added) or ((client_data or {}).get("subId") if isinstance(client_data, dict) else None)
    return (str(sub_id) if sub_id else None, build_subscription_url(context, str(sub_id)) if sub_id else None)


def panel_subscription_url(added, context: dict, sub_id) -> str | None:
    """The customer's subscription link for a freshly created client.

    PasarGuard returns the finished link with the user (subscription_url).
    3x-ui returns a subId and the link is built from the panel's template.
    """
    user = added.get("obj") if isinstance(added, dict) and isinstance(added.get("obj"), dict) else added
    if isinstance(user, dict) and user.get("subscription_url"):
        return str(user["subscription_url"])
    return build_subscription_url(context, sub_id) if sub_id else None


async def provision_xui_subscription(context: dict, email: str, days: int, volume_gb: float, telegram_id: int):
    client = panel_client(context)
    inbound_ids = category_inbound_ids(context)
    if not inbound_ids:
        raise XUIError("برای این محصول inbound انتخاب نشده است.")
    requested_email = email
    for suffix_attempt in range(20):
        candidate_email = requested_email if suffix_attempt == 0 else f"{requested_email}_{suffix_attempt + 1}"
        requested_sub_id = new_sub_id()
        try:
            added = await client.add_client(
                email=candidate_email, total_gb=volume_gb, duration_days=days,
                telegram_id=telegram_id, inbound_ids=inbound_ids,
                start_after_first_use=True, sub_id=requested_sub_id,
            )
            email = candidate_email
            break
        except XUIError as error:
            if "email already in use" not in str(error).lower() and "already exists" not in str(error).lower():
                raise
            if suffix_attempt == 19:
                raise XUIError("برای این کاربر نام یکتای بیشتری در پنل پیدا نشد.") from error
    else:
        raise XUIError("ساخت کلاینت در پنل ناموفق بود.")
    # From here on the client exists on the panel. Anything that fails must not
    # leave it behind: the customer would get no link while the panel keeps a
    # live user nobody in this bot knows about.
    try:
        sub_id = parse_xui_sub_id(added)
        if not sub_id:
            try:
                sub_id = await client.get_client_sub_id(email)
            except XUIError:
                pass
        if not sub_id or str(sub_id) == str(requested_sub_id):
            try:
                verified_client = await client.get_client(email)
                persisted_sub_id = parse_xui_sub_id({"success": True, "obj": verified_client})
            except XUIError:
                persisted_sub_id = None
                verified_client = None
            if persisted_sub_id:
                sub_id = persisted_sub_id
            if isinstance(verified_client, dict) and verified_client.get("subscription_url") and isinstance(added, dict):
                # PasarGuard: the read-back carries the link even if the add response did not.
                added = {"success": True, "obj": {**(added.get("obj") if isinstance(added.get("obj"), dict) else {}), **verified_client}}
        if not sub_id:
            raise XUIError("پنل subId نساخت؛ لینک Subscription قابل ارسال نیست.")
        subscription_url = panel_subscription_url(added, context, sub_id)
        if not subscription_url:
            raise XUIError("لینک Subscription نمونهٔ پنل تنظیم نشده است.")
    except Exception:
        await remove_orphan_client(client, email)
        raise
    return {"links": [subscription_url], "sub_id": sub_id, "subscription_url": subscription_url, "email": email}


async def remove_orphan_client(client, email: str) -> None:
    """Best effort: delete a client that was created but could not be delivered."""
    try:
        await client.delete_client(email)
        print(f"Removed panel client {email!r} after a failed provisioning step.", flush=True)
    except Exception as cleanup_error:
        print(f"Could not remove panel client {email!r} after a failed provisioning step: {cleanup_error}", flush=True)


def save_trial_claim(telegram_id: int, config: str) -> bool:
    """Reserve the trial atomically.

    Returns False when the row already exists, so two racing taps can never
    both pass the has_claimed_trial() pre-check and both provision.
    """
    connection = get_db()
    try:
        connection.execute(
            "INSERT INTO trial_claims (telegram_id, config, claimed_at, status) VALUES (?, ?, ?, 'active')",
            (telegram_id, config, now_text()),
        )
        connection.commit()
        return True
    except sqlite3.IntegrityError:
        connection.rollback()
        return False
    finally:
        connection.close()


def release_trial_claim(telegram_id: int) -> None:
    """Undo a reservation whose provisioning or delivery failed."""
    connection = get_db()
    try:
        connection.execute("DELETE FROM trial_claims WHERE telegram_id = ?", (telegram_id,))
        connection.commit()
    finally:
        connection.close()


async def claim_trial(telegram_id: int):
    """Create a panel-backed trial; manual trial inventory is disabled."""
    setting = get_trial_settings()
    if not setting or not setting["active"] or not setting["category_id"]:
        return {"success": False, "message": "سرویس تست پنلی هنوز تنظیم نشده است."}
    category = get_category_with_panel(setting["category_id"])
    if category is None or not category_inbound_ids(category):
        return {"success": False, "message": "مدل inbound تست پنلی معتبر نیست."}
    connection = get_db()
    existing = connection.execute("SELECT id FROM trial_claims WHERE telegram_id = ? AND status = 'active'", (telegram_id,)).fetchone()
    connection.close()
    if existing:
        return {"success": False, "message": "شما قبلاً از تست رایگان استفاده کرده‌اید."}
    email = f"trial_{telegram_id}_{secrets.token_hex(3)}"
    result = await create_xui_subscription(category, email, int(setting["duration_days"]), float(setting["volume_gb"]), telegram_id=telegram_id)
    subscription_url = result.get("subscription_url") or result.get("config")
    save_trial_claim(telegram_id, subscription_url)
    return {"success": True, "config": subscription_url, "subscription_url": subscription_url, "sub_id": result.get("sub_id"), "xui_email": email}


# =========================================================
# دیتابیس سفارش‌ها
# =========================================================

def get_order(order_id: int):
    connection = get_db()

    order = connection.execute(
        """
        SELECT
            orders.*,
            products.name AS product_name,
            products.duration_days,
            products.volume_gb,
            orders.amount AS price,
            products.price AS product_price,
            products.category_id,
            categories.name AS category_name,
            categories.panel_id,
            categories.inbound_ids,
            xui_panels.base_url,
            xui_panels.api_token,
            xui_panels.subscription_url AS panel_subscription_url,
            (SELECT subscription_template FROM xui_panel_settings
             WHERE panel_id = xui_panels.id) AS subscription_template
        FROM orders
        JOIN products ON products.id = orders.product_id
        LEFT JOIN categories ON categories.id = products.category_id
        LEFT JOIN xui_panels ON xui_panels.id = categories.panel_id
        WHERE orders.id = ?
        """,
        (order_id,),
    ).fetchone()

    connection.close()
    return order


def get_active_order(telegram_id: int, product_id: int):
    """Return only an unpaid order that is still within its payment window."""
    connection = get_db()
    order = connection.execute(
        """
        SELECT orders.*, products.category_id
        FROM orders JOIN products ON products.id = orders.product_id
        WHERE orders.telegram_id = ?
          AND orders.product_id = ?
          AND orders.status IN ('pending_payment', 'pending_admin')
          AND orders.expires_at > ?
        ORDER BY orders.id DESC
        LIMIT 1
        """,
        (telegram_id, product_id, now_text()),
    ).fetchone()
    connection.close()
    return order


def has_plan_order_under_review(telegram_id: int, product_id: int) -> bool:
    """True while a receipt for this custom plan is waiting for the admins."""
    connection = get_db()
    try:
        row = connection.execute(
            """
            SELECT 1 FROM orders
            WHERE telegram_id = ? AND product_id = ? AND status = 'pending_admin'
              AND expires_at > ?
            LIMIT 1
            """,
            (telegram_id, product_id, now_text()),
        ).fetchone()
    finally:
        connection.close()
    return row is not None


def cancel_open_plan_orders(telegram_id: int, product_id: int) -> int:
    """Cancel the customer's still-unpaid orders for one custom plan.

    Used when the same plan is ordered again with another size. Only
    'pending_payment' orders are cancelled: one whose receipt is already
    waiting for the admins stays, and the caller then returns it.
    """
    ts = now_text()
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            """
            SELECT id FROM orders
            WHERE telegram_id = ? AND product_id = ? AND status = 'pending_payment'
            """,
            (telegram_id, product_id),
        ).fetchall()
        for row in rows:
            discounts_mod.release_order_discount_in_tx(connection, row["id"], ts)
        cursor = connection.execute(
            """
            UPDATE orders SET status = 'cancelled'
            WHERE telegram_id = ? AND product_id = ? AND status = 'pending_payment'
            """,
            (telegram_id, product_id),
        )
        connection.commit()
        return cursor.rowcount
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def expire_unpaid_orders(telegram_id: int, product_id: int) -> int:
    """Close stale unpaid orders before creating a new order."""
    ts = now_text()
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute(
            """
            SELECT id FROM orders
            WHERE telegram_id = ? AND product_id = ?
              AND status IN ('pending_payment', 'pending_admin')
              AND expires_at <= ?
            """,
            (telegram_id, product_id, ts),
        ).fetchall()
        for row in rows:
            discounts_mod.release_order_discount_in_tx(connection, row["id"], ts)
        cursor = connection.execute(
            """
            UPDATE orders SET status = 'expired'
            WHERE telegram_id = ? AND product_id = ?
              AND status IN ('pending_payment', 'pending_admin')
              AND expires_at <= ?
            """,
            (telegram_id, product_id, ts),
        )
        connection.commit()
        return cursor.rowcount
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def create_order(
    telegram_id: int,
    product_id: int,
    duration_days: int | None = None,
    volume_gb: float | None = None,
):
    product = get_product(product_id)

    if product is None:
        return None, "محصول پیدا نشد."

    if is_custom_plan(product) and (duration_days is None or volume_gb is None):
        # A plan has no fixed size: selling it "as is" would hand out the
        # minimum package for the base price without the customer choosing it.
        return None, "برای کانفیگ دلخواه اول حجم و مدت را انتخاب کن."

    if is_custom_plan(product):
        final_duration = int(duration_days)
        final_volume = float(volume_gb)
        try:
            amount = custom_config_price(product, final_volume, final_duration)
        except ValueError:
            return None, "حجم یا مدت انتخاب‌شده در بازه‌ی این کانفیگ دلخواه نیست؛ دوباره از اول انتخاب کن."
    else:
        final_duration = int(product["duration_days"]) if product["duration_days"] is not None else 0
        final_volume = float(product["volume_gb"]) if product["volume_gb"] is not None else 0.0
        # قیمت پایه پس از اعمال تخفیف نمایندگی (در صورت وجود)
        amount = price_for_user(telegram_id, float(product["price"]))

    if product["category_id"] is None and get_stock(product_id) <= 0:
        return None, "موجودی محصول تمام شده است."

    old_order = get_active_order(
        telegram_id,
        product_id,
    )

    if old_order and (
        not is_custom_plan(product)
        or (int(old_order["duration_days"]), float(old_order["volume_gb"]), float(old_order["amount"]))
        == (final_duration, final_volume, float(amount))
    ):
        return old_order, None

    if is_custom_plan(product) and has_plan_order_under_review(telegram_id, product_id):
        # Their receipt for this plan is already with the admins. A second live
        # order for the same plan could be approved too and provision twice.
        return None, (
            "رسیدِ سفارش قبلی همین کانفیگ هنوز در حال بررسی است. "
            "بعد از نتیجه‌ی آن می‌توانی دوباره با حجم و مدت دلخواه سفارش بدهی."
        )

    if is_custom_plan(product):
        # The earlier unpaid order is for a package the customer no longer
        # wants. Keeping it would leave two live orders with two amounts for
        # one plan, and the old payment button would still charge the old one.
        cancel_open_plan_orders(telegram_id, product_id)

    created_at = datetime.now()

    expires_at = created_at + timedelta(
        minutes=AUTO_APPROVE_MINUTES
    )

    connection = get_db()
    try:
        cursor = connection.execute(
            """
            INSERT INTO orders (
                telegram_id,
                product_id,
                amount,
                original_amount,
                discount_amount,
                status,
                created_at,
                expires_at,
                duration_days,
                volume_gb
            )
            VALUES (
                ?, ?, ?, ?, 0, 'pending_payment', ?, ?, ?, ?
            )
            """,
            (
                telegram_id,
                product_id,
                amount,
                amount,
                created_at.isoformat(
                    timespec="seconds"
                ),
                expires_at.isoformat(
                    timespec="seconds"
                ),
                final_duration,
                final_volume,
            ),
        )

        connection.commit()

        order = connection.execute(
            """
            SELECT *
            FROM orders
            WHERE id = ?
            """,
            (cursor.lastrowid,),
        ).fetchone()

        return order, None
    finally:
        connection.close()


def update_order_proof(
    order_id: int,
    proof_type: str,
    proof_file_id: str | None = None,
    proof_text: str | None = None,
):
    connection = get_db()

    cursor = connection.execute(
        """
        UPDATE orders
        SET
            status = 'pending_admin',
            proof_type = ?,
            proof_file_id = ?,
            proof_text = ?
        WHERE id = ?
        AND status = 'pending_payment'
        """,
        (
            proof_type,
            proof_file_id,
            proof_text,
            order_id,
        ),
    )

    connection.commit()

    updated = cursor.rowcount > 0

    connection.close()
    return updated


def cancel_order(
    order_id: int,
    telegram_id: int,
):
    ts = now_text()
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            """
            UPDATE orders
            SET status = 'cancelled'
            WHERE id = ?
            AND telegram_id = ?
            AND status IN (
                'pending_payment',
                'pending_admin'
            )
            """,
            (
                order_id,
                telegram_id,
            ),
        )
        cancelled = cursor.rowcount > 0
        if cancelled:
            discounts_mod.release_order_discount_in_tx(connection, order_id, ts)
        connection.commit()
        return cancelled
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_latest_waiting_order(
    telegram_id: int,
):
    connection = get_db()

    order = connection.execute(
        """
        SELECT *
        FROM orders
        WHERE telegram_id = ?
        AND status = 'pending_payment'
        ORDER BY id DESC
        LIMIT 1
        """,
        (telegram_id,),
    ).fetchone()

    connection.close()
    return order


def requeue_stale_provisioning_orders() -> int:
    """Hand orders stuck in 'provisioning' back to the admin queue.

    A crash or restart between the two panel calls leaves the order in
    'provisioning' forever: approve/reject/cancel all refuse that status and
    the user cannot start a new order. Anything older than
    PROVISIONING_STALE_MINUTES is treated as abandoned.
    """
    cutoff = (datetime.now() - timedelta(minutes=PROVISIONING_STALE_MINUTES)).isoformat(timespec="seconds")
    connection = get_db()
    try:
        cursor = connection.execute(
            """
            UPDATE orders
            SET status = 'pending_admin'
            WHERE status = 'provisioning'
              AND approved_at IS NOT NULL AND approved_at <= ?
            """,
            (cutoff,),
        )
        connection.commit()
        return cursor.rowcount
    finally:
        connection.close()


def _rows_past_deadline(table: str):
    """pending_admin rows of `table` whose deadline has passed."""
    connection = get_db()
    try:
        return connection.execute(
            f"""
            SELECT id
            FROM {table}
            WHERE status = 'pending_admin'
            AND expires_at <= ?
            ORDER BY id ASC
            """,
            (now_text(),),
        ).fetchall()
    finally:
        connection.close()


def get_expired_orders():
    """Orders the auto-approve worker may approve.

    Empty unless AUTO_APPROVE_UNREVIEWED is on: an unreviewed receipt is not
    proof of payment.
    """
    return _rows_past_deadline("orders") if AUTO_APPROVE_UNREVIEWED else []


def get_expired_topups():
    """Top-ups the auto-approve worker may credit (same opt-in as orders)."""
    return _rows_past_deadline("topup_requests") if AUTO_APPROVE_UNREVIEWED else []


def approve_manual_order(
    order_id: int,
    approved_by: int,
):
    """
    تأیید سفارش و کم‌کردن موجودی در یک تراکنش انجام می‌شود.
    به این ترتیب دو ادمین نمی‌توانند یک کانفیگ را همزمان بفروشند.
    """

    connection = get_db()

    try:
        connection.execute(
            "BEGIN IMMEDIATE"
        )

        order = connection.execute(
            """
            SELECT
                orders.*,
                products.name AS product_name,
                products.duration_days,
                products.volume_gb,
                products.price
            FROM orders
            JOIN products
                ON products.id = orders.product_id
            WHERE orders.id = ?
            """,
            (order_id,),
        ).fetchone()

        if order is None:
            connection.rollback()

            return {
                "success": False,
                "message": "سفارش پیدا نشد.",
            }

        # اول اسنپ‌شات خود سفارش (لحظه خرید)، سپس fallback روی جدول محصول.
        duration_days = None
        volume_gb = None
        if order["duration_days"] is not None:
            try:
                duration_days = int(order["duration_days"])
            except (TypeError, ValueError):
                duration_days = None
        if order["volume_gb"] is not None:
            try:
                volume_gb = float(order["volume_gb"])
            except (TypeError, ValueError):
                volume_gb = None
        if duration_days is None:
            duration_days = int(order["duration_days"]) if order["duration_days"] is not None else 0
        if volume_gb is None:
            volume_gb = float(order["volume_gb"]) if order["volume_gb"] is not None else 0.0

        if order["status"] == "approved":
            connection.rollback()

            return {
                "success": False,
                "message": "این سفارش قبلاً تأیید شده است.",
            }

        if order["status"] == "rejected":
            connection.rollback()

            return {
                "success": False,
                "message": "این سفارش قبلاً رد شده است.",
            }

        if order["status"] == "cancelled":
            connection.rollback()

            return {
                "success": False,
                "message": "این سفارش لغو شده است.",
            }

        inventory = connection.execute(
            """
            SELECT *
            FROM inventory
            WHERE product_id = ?
            AND status = 'available'
            ORDER BY id ASC
            LIMIT 1
            """,
            (order["product_id"],),
        ).fetchone()

        if inventory is None:
            connection.rollback()

            return {
                "success": False,
                "message": "موجودی این محصول تمام شده است.",
            }

        approved_at = now_text()

        connection.execute(
            """
            UPDATE inventory
            SET
                status = 'sold',
                sold_to = ?,
                sold_at = ?
            WHERE id = ?
            AND status = 'available'
            """,
            (
                order["telegram_id"],
                approved_at,
                inventory["id"],
            ),
        )

        connection.execute(
            """
            UPDATE orders
            SET
                status = 'approved',
                approved_at = ?,
                approved_by = ?,
                delivered_config = ?
            WHERE id = ?
            """,
            (
                approved_at,
                approved_by,
                inventory["config"],
                order_id,
            ),
        )
        discounts_mod.consume_order_discount_in_tx(connection, order_id, approved_at)

        connection.commit()

        return {
            "success": True,
            "telegram_id": order["telegram_id"],
            "product_name": order["product_name"],
            "duration_days": duration_days,
            "volume_gb": volume_gb,
            "price": order["amount"],
            "config": inventory["config"],
        }

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


def _xui_order_context(order_id: int):
    connection = get_db()
    row = connection.execute(
        """
        SELECT orders.*, products.name AS product_name, products.duration_days,
               products.volume_gb, products.price, products.category_id,
               categories.inbound_ids, categories.panel_id,
               xui_panels.base_url, xui_panels.api_token, xui_panels.panel_type,
               xui_panels.subscription_url AS panel_subscription_url,
               (SELECT subscription_template FROM xui_panel_settings
                WHERE panel_id = xui_panels.id) AS subscription_template
        FROM orders
        JOIN products ON products.id = orders.product_id
        JOIN categories ON categories.id = products.category_id
        JOIN xui_panels ON xui_panels.id = categories.panel_id
        WHERE orders.id = ? AND products.category_id IS NOT NULL
          AND categories.active = 1 AND xui_panels.active = 1
        """,
        (order_id,),
    ).fetchone()
    connection.close()
    return row


def _set_order_xui_pending(order_id: int):
    connection = get_db()
    cursor = connection.execute(
        "UPDATE orders SET status = 'provisioning' WHERE id = ? AND status IN ('pending_admin', 'pending_payment')",
        (order_id,),
    )
    connection.commit()
    connection.close()
    return cursor.rowcount > 0


def _mark_order_xui_failed(order_id: int):
    connection = get_db()
    connection.execute("UPDATE orders SET status = 'pending_admin' WHERE id = ? AND status = 'provisioning'", (order_id,))
    connection.commit()
    connection.close()


def _finish_xui_order(order_id: int, approved_by: int, email: str, links: list[str], sub_id: str | None = None, subscription_url: str | None = None):
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        order = connection.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None or order["status"] != "provisioning":
            connection.rollback()
            return {"success": False, "message": "این سفارش دیگر قابل پردازش نیست."}
        # مدت/حجم اول از اسنپ‌شات خود سفارش (لحظه خرید) خوانده می‌شود تا
        # ویرایش یا حذف محصول روی سفارش‌های قدیمی اثر نگذارد. اگر دیتابیس
        # قدیمی است و ستون خالی است، از جدول products می‌خوانیم.
        product = connection.execute(
            """SELECT products.name, products.duration_days, products.volume_gb
               FROM products WHERE products.id = ?""", (order["product_id"],)).fetchone()
        product_name = product["name"] if product is not None else "اشتراک"
        duration_days = int(product["duration_days"]) if product is not None and product["duration_days"] is not None else 0
        volume_gb = float(product["volume_gb"]) if product is not None and product["volume_gb"] is not None else 0.0
        if order["duration_days"] is not None:
            try:
                duration_days = int(order["duration_days"])
            except (TypeError, ValueError):
                pass
        if order["volume_gb"] is not None:
            try:
                volume_gb = float(order["volume_gb"])
            except (TypeError, ValueError):
                pass
        if duration_days <= 0 and product is not None:
            duration_days = int(product["duration_days"] or 0)
        if volume_gb <= 0 and product is not None:
            volume_gb = float(product["volume_gb"] or 0.0)
        delivered = "\n".join(links)
        approved_at = now_text()
        connection.execute(
            """
            UPDATE orders SET status = 'approved', approved_at = ?, approved_by = ?,
                delivered_config = ?, xui_email = ?, subscription_url = ?, sub_id = ? WHERE id = ?
            """,
            (approved_at, approved_by, delivered, email, subscription_url, sub_id, order_id),
        )
        discounts_mod.consume_order_discount_in_tx(connection, order_id, approved_at)
        connection.commit()
        return {
            "success": True,
            "telegram_id": order["telegram_id"],
            "product_name": product_name,
            "duration_days": duration_days,
            "volume_gb": volume_gb,
            "price": order["amount"],
            "config": delivered,
            "xui_email": email,
            "links": links,
            "subscription_url": subscription_url,
            "sub_id": sub_id,
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


async def approve_xui_order(order_id: int, approved_by: int):
    context = _xui_order_context(order_id)
    if context is None:
        return None
    if context["status"] == "approved":
        return {"success": False, "message": "این سفارش قبلاً تأیید شده است."}
    if not _set_order_xui_pending(order_id):
        return {"success": False, "message": "این سفارش دیگر قابل پردازش نیست."}
    email = make_client_name_for_user(context["telegram_id"], order_id)
    try:
        provisioned = await provision_xui_subscription(
            dict(context), email, int(context["duration_days"]),
            float(context["volume_gb"]), int(context["telegram_id"]),
        )
        return _finish_xui_order(
            order_id, approved_by, email, provisioned["links"],
            provisioned.get("sub_id"), provisioned.get("subscription_url"),
        )
    except Exception:
        _mark_order_xui_failed(order_id)
        raise


async def pay_xui_order_with_wallet(order_id: int):
    context = _xui_order_context(order_id)
    if context is None:
        return None
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        order = connection.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        user = connection.execute("SELECT * FROM users WHERE telegram_id = ?", (context["telegram_id"],)).fetchone()
        if order is None or order["status"] != "pending_payment":
            connection.rollback()
            return {"success": False, "message": "این سفارش دیگر قابل پرداخت نیست."}
        if user is None or float(user["balance"]) < float(order["amount"]):
            connection.rollback()
            return {"success": False, "message": "موجودی کیف پول کافی نیست."}
        connection.execute("UPDATE users SET balance = balance - ?, updated_at = ? WHERE telegram_id = ?", (order["amount"], now_text(), context["telegram_id"]))
        connection.execute("INSERT INTO wallet_transactions (telegram_id, amount, type, note, created_at) VALUES (?, ?, 'purchase', ?, ?)", (context["telegram_id"], -float(order["amount"]), f"خرید سفارش #{order_id}", now_text()))
        connection.execute("UPDATE orders SET status = 'provisioning' WHERE id = ?", (order_id,))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    email = make_client_name_for_user(context["telegram_id"], order_id)
    try:
        provisioned = await provision_xui_subscription(
            dict(context), email, int(context["duration_days"]),
            float(context["volume_gb"]), int(context["telegram_id"]),
        )
        return _finish_xui_order(
            order_id, 0, email, provisioned["links"],
            provisioned.get("sub_id"), provisioned.get("subscription_url"),
        )
    except Exception:
        _mark_order_xui_failed(order_id)
        # در صورت شکست ساخت کلاینت، مبلغ به کیف پول برمی‌گردد.
        adjust_balance(context["telegram_id"], float(context["amount"]), "refund", note=f"بازگشت سفارش #{order_id}")
        raise


def approve_order(order_id: int, approved_by: int):
    return approve_manual_order(order_id, approved_by)


def pay_order_with_wallet(order_id: int):
    """پرداخت محصول دستی از کیف پول در یک تراکنش امن."""
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        order = connection.execute(
            """
            SELECT orders.*, products.name AS product_name,
                   products.duration_days, products.volume_gb, products.price,
                   products.category_id
            FROM orders JOIN products ON products.id = orders.product_id
            WHERE orders.id = ?
            """,
            (order_id,),
        ).fetchone()
        if order is None:
            connection.rollback()
            return {"success": False, "message": "سفارش پیدا نشد."}
        if order["status"] != "pending_payment":
            connection.rollback()
            return {"success": False, "message": "این سفارش دیگر قابل پرداخت نیست."}
        if order["category_id"] is not None:
            connection.rollback()
            return {"success": False, "message": "این محصول باید از مسیر پنل پرداخت شود."}
        user = connection.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (order["telegram_id"],)
        ).fetchone()
        inventory = connection.execute(
            """
            SELECT * FROM inventory
            WHERE product_id = ? AND status = 'available'
            ORDER BY id ASC LIMIT 1
            """,
            (order["product_id"],),
        ).fetchone()
        if user is None:
            connection.rollback()
            return {"success": False, "message": "کاربر پیدا نشد."}
        if float(user["balance"]) < float(order["amount"]):
            connection.rollback()
            return {"success": False, "message": "موجودی کیف پول کافی نیست."}
        if inventory is None:
            connection.rollback()
            return {"success": False, "message": "موجودی این محصول تمام شده است."}
        approved_at = now_text()
        new_balance = float(user["balance"]) - float(order["amount"])
        connection.execute(
            "UPDATE users SET balance = ?, updated_at = ? WHERE telegram_id = ?",
            (new_balance, approved_at, order["telegram_id"]),
        )
        connection.execute(
            """
            INSERT INTO wallet_transactions
                (telegram_id, amount, type, note, admin_id, created_at)
            VALUES (?, ?, 'purchase', ?, NULL, ?)
            """,
            (order["telegram_id"], -float(order["amount"]),
             f"خرید محصول #{order['product_id']} (سفارش #{order_id})", approved_at),
        )
        connection.execute(
            """
            UPDATE inventory SET status = 'sold', sold_to = ?, sold_at = ?
            WHERE id = ? AND status = 'available'
            """,
            (order["telegram_id"], approved_at, inventory["id"]),
        )
        connection.execute(
            """
            UPDATE orders SET status = 'approved', approved_at = ?, approved_by = 0,
                delivered_config = ? WHERE id = ?
            """,
            (approved_at, inventory["config"], order_id),
        )
        discounts_mod.consume_order_discount_in_tx(connection, order_id, approved_at)
        connection.commit()
        return {
            "success": True,
            "telegram_id": order["telegram_id"],
            "product_name": order["product_name"],
            "duration_days": order["duration_days"],
            "volume_gb": order["volume_gb"],
            "price": order["amount"],
            "config": inventory["config"],
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# =========================================================
# دیتابیس درخواست‌های شارژ کیف پول
# =========================================================

def get_topup(topup_id: int):
    connection = get_db()

    topup = connection.execute(
        """
        SELECT *
        FROM topup_requests
        WHERE id = ?
        """,
        (topup_id,),
    ).fetchone()

    connection.close()
    return topup


def get_active_topup(telegram_id: int):
    connection = get_db()

    topup = connection.execute(
        """
        SELECT *
        FROM topup_requests
        WHERE telegram_id = ?
        AND status IN (
            'pending_payment',
            'pending_admin'
        )
        ORDER BY id DESC
        LIMIT 1
        """,
        (telegram_id,),
    ).fetchone()

    connection.close()
    return topup


def create_topup_request(
    telegram_id: int,
    amount: float,
):
    old_topup = get_active_topup(telegram_id)

    if old_topup:
        return old_topup

    created_at = datetime.now()

    expires_at = created_at + timedelta(
        minutes=AUTO_APPROVE_MINUTES
    )

    connection = get_db()

    cursor = connection.execute(
        """
        INSERT INTO topup_requests (
            telegram_id,
            amount,
            status,
            created_at,
            expires_at
        )
        VALUES (
            ?, ?, 'pending_payment', ?, ?
        )
        """,
        (
            telegram_id,
            amount,
            created_at.isoformat(timespec="seconds"),
            expires_at.isoformat(timespec="seconds"),
        ),
    )

    connection.commit()

    topup = connection.execute(
        """
        SELECT *
        FROM topup_requests
        WHERE id = ?
        """,
        (cursor.lastrowid,),
    ).fetchone()

    connection.close()

    return topup


def update_topup_proof(
    topup_id: int,
    proof_type: str,
    proof_file_id: str | None = None,
    proof_text: str | None = None,
):
    connection = get_db()

    cursor = connection.execute(
        """
        UPDATE topup_requests
        SET
            status = 'pending_admin',
            proof_type = ?,
            proof_file_id = ?,
            proof_text = ?
        WHERE id = ?
        AND status = 'pending_payment'
        """,
        (
            proof_type,
            proof_file_id,
            proof_text,
            topup_id,
        ),
    )

    connection.commit()

    updated = cursor.rowcount > 0

    connection.close()
    return updated


def cancel_topup(
    topup_id: int,
    telegram_id: int,
):
    connection = get_db()

    cursor = connection.execute(
        """
        UPDATE topup_requests
        SET status = 'cancelled'
        WHERE id = ?
        AND telegram_id = ?
        AND status IN (
            'pending_payment',
            'pending_admin'
        )
        """,
        (
            topup_id,
            telegram_id,
        ),
    )

    connection.commit()

    cancelled = cursor.rowcount > 0

    connection.close()
    return cancelled


def approve_topup(
    topup_id: int,
    approved_by: int,
):
    """
    تأیید شارژ و افزایش موجودی کیف پول در یک تراکنش امن.
    """

    connection = get_db()

    try:
        connection.execute("BEGIN IMMEDIATE")

        topup = connection.execute(
            """
            SELECT *
            FROM topup_requests
            WHERE id = ?
            """,
            (topup_id,),
        ).fetchone()

        if topup is None:
            connection.rollback()

            return {
                "success": False,
                "message": "درخواست پیدا نشد.",
            }

        if topup["status"] != "pending_admin":
            connection.rollback()

            return {
                "success": False,
                "message": "این درخواست قبلاً بررسی شده است.",
            }

        user = connection.execute(
            """
            SELECT *
            FROM users
            WHERE telegram_id = ?
            """,
            (topup["telegram_id"],),
        ).fetchone()

        if user is None:
            connection.rollback()

            return {
                "success": False,
                "message": "کاربر پیدا نشد.",
            }

        approved_at = now_text()

        new_balance = float(user["balance"]) + float(
            topup["amount"]
        )

        connection.execute(
            """
            UPDATE users
            SET balance = ?, updated_at = ?
            WHERE telegram_id = ?
            """,
            (
                new_balance,
                approved_at,
                topup["telegram_id"],
            ),
        )

        connection.execute(
            """
            INSERT INTO wallet_transactions (
                telegram_id,
                amount,
                type,
                note,
                admin_id,
                created_at
            )
            VALUES (?, ?, 'topup', ?, ?, ?)
            """,
            (
                topup["telegram_id"],
                float(topup["amount"]),
                f"شارژ کیف پول (درخواست #{topup_id})",
                approved_by,
                approved_at,
            ),
        )

        connection.execute(
            """
            UPDATE topup_requests
            SET
                status = 'approved',
                approved_at = ?,
                approved_by = ?
            WHERE id = ?
            """,
            (
                approved_at,
                approved_by,
                topup_id,
            ),
        )

        connection.commit()

        return {
            "success": True,
            "telegram_id": topup["telegram_id"],
            "amount": topup["amount"],
            "new_balance": new_balance,
        }

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


def reject_topup(
    topup_id: int,
    admin_id: int,
):
    connection = get_db()

    cursor = connection.execute(
        """
        UPDATE topup_requests
        SET
            status = 'rejected',
            rejected_at = ?,
            rejected_by = ?
        WHERE id = ?
        AND status = 'pending_admin'
        """,
        (
            now_text(),
            admin_id,
            topup_id,
        ),
    )

    connection.commit()

    rejected = cursor.rowcount > 0

    connection.close()
    return rejected


def reject_order(
    order_id: int,
    admin_id: int,
):
    ts = now_text()
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            """
            UPDATE orders
            SET
                status = 'rejected',
                rejected_at = ?,
                rejected_by = ?
            WHERE id = ?
            AND status = 'pending_admin'
            """,
            (
                ts,
                admin_id,
                order_id,
            ),
        )

        rejected = cursor.rowcount > 0
        if rejected:
            discounts_mod.release_order_discount_in_tx(connection, order_id, ts)
        connection.commit()
        return rejected
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# =========================================================
# ارسال محصول به کاربر
# =========================================================

def subscriptions_keyboard(orders):
    buttons = []
    for order in orders:
        buttons.append([
            InlineKeyboardButton(
                text=f"📊 بررسی مصرف #{order['id']}",
                callback_data=f"subscription_traffic:{order['id']}",
            )
        ])
    buttons.append([InlineKeyboardButton(text="❌ بستن", callback_data="close_message")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def send_subscription_to_user(telegram_id: int, title: str, links: list[str], product_name: str, duration_days: int, volume_gb: float, price: float | None = None):
    if not links:
        raise XUIError("لینک Subscription ساخته نشد.")
    subscription = links[0]
    details = (
        f"📦 محصول: <b>{html.escape(product_name)}</b>\n"
        f"⏳ مدت: <b>{duration_days}</b> روز\n"
        f"📊 حجم: <b>{volume_gb}</b> GB\n"
    )
    if price is not None:
        details += f"💰 مبلغ: <b>{price:,.0f}</b> تومان\n"
    details += "\n🔗 <b>لینک Subscription:</b>\n<code>" + html.escape(subscription) + "</code>"
    caption = f"✅ <b>{html.escape(title)}</b>\n\n{details}\n\n📱 QR Code همین لینک را در برنامه VPN اسکن کن."
    await bot.send_photo(
        telegram_id,
        BufferedInputFile(qr_png_bytes(subscription), filename="subscription-qr.png"),
        caption=caption,
        parse_mode="HTML",
        reply_markup=get_main_keyboard(),
    )


async def deliver_product_safely(result: dict) -> bool:
    """Deliver a paid subscription; never let a Telegram delivery error escape.

    By the time this runs the customer has paid and the panel user exists.
    If the message cannot be sent (user blocked the bot, chat gone, network),
    they must still be told where to find their subscription.
    """
    try:
        await send_product_to_user(result)
        return True
    except Exception as error:
        print(f"Could not deliver subscription for order of user {result.get('telegram_id')}: {type(error).__name__}: {error}", flush=True)
        try:
            await bot.send_message(
                result["telegram_id"],
                "✅ اشتراک شما ساخته شد، ولی نمایش لینک با خطا روبه‌رو شد.\n"
                "از دکمه «📦 اشتراک‌های من» لینک اتصال را بگیر؛ اگر دیده نشد، یک‌بار ربات را باز کن.",
                reply_markup=get_main_keyboard(),
            )
        except Exception as retry_error:
            print(f"Could not reach user {result.get('telegram_id')} about their subscription: {retry_error}", flush=True)
        return False


async def send_product_to_user(result: dict):
    if result.get("subscription_url"):
        await send_subscription_to_user(
            result["telegram_id"],
            title="پرداخت تأیید شد.",
            links=[result["subscription_url"]],
            product_name=result["product_name"],
            duration_days=int(result["duration_days"]),
            volume_gb=float(result["volume_gb"]),
            price=float(result.get("price") or 0),
        )
        return
    safe_product_name = html.escape(
        result["product_name"]
    )

    safe_config = html.escape(
        result["config"]
    )

    await bot.send_message(
        result["telegram_id"],
        "✅ <b>پرداخت تأیید شد.</b>\n\n"
        f"📦 محصول: <b>{safe_product_name}</b>\n"
        f"⏳ مدت: <b>{result['duration_days']}</b> روز\n"
        f"📊 حجم: <b>{result['volume_gb']}</b> GB\n"
        f"💰 مبلغ: <b>{result['price']:,.0f}</b> تومان\n\n"
        "🔐 <b>لینک‌های اتصال شما:</b>\n"
        f"<code>{safe_config}</code>\n\n"
        "لینک‌ها را کپی کن و داخل برنامه اتصال وارد کن.",
        parse_mode="HTML",
        reply_markup=get_main_keyboard(),
    )


# =========================================================
# ارسال رسید برای ادمین‌ها
# =========================================================

def order_admin_caption(order) -> str:
    """The text admins get with a payment receipt.

    Shows what the customer actually bought: for a custom plan that is the
    size and duration they chose, which live on the order row.
    """
    username_text = "بدون یوزرنیم"

    connection = get_db()

    user = connection.execute(
        """
        SELECT *
        FROM users
        WHERE telegram_id = ?
        """,
        (order["telegram_id"],),
    ).fetchone()

    connection.close()

    if user and user["username"]:
        username_text = (
            "@" + html.escape(user["username"])
        )

    proof_text = html.escape(
        order["proof_text"] or "بدون توضیح"
    )

    discount_block = ""
    if order["discount_code"] and float(order["discount_amount"] or 0) > 0:
        orig_val = float(order["original_amount"] or order["amount"])
        disc_val = float(order["discount_amount"] or 0)
        discount_block = (
            f"🏷 کد تخفیف: <code>{html.escape(str(order['discount_code']))}</code> "
            f"(اصل: <s>{orig_val:,.0f}</s> | تخفیف: <b>−{disc_val:,.0f}</b> تومان)\n"
        )

    return (
        "💳 <b>رسید پرداخت جدید</b>\n\n"
        f"🧾 شماره سفارش: "
        f"<code>{order['id']}</code>\n"
        f"🆔 آیدی کاربر: "
        f"<code>{order['telegram_id']}</code>\n"
        f"👤 یوزرنیم: {username_text}\n"
        f"📦 محصول: "
        f"<b>{html.escape(order['product_name'])}</b>\n"
        f"⏳ مدت: <b>{order['duration_days']}</b> روز\n"
        f"📊 حجم: <b>{order['volume_gb']}</b> گیگ\n"
        f"{discount_block}"
        f"💰 مبلغ قابل پرداخت: <b>{order['amount']:,.0f}</b> تومان\n"
        f"🔗 نوع اتصال: "
        f"{'خودکار از پنل' if order['category_id'] else 'دستی'}\n"
        f"📝 توضیحات رسید:\n{proof_text}\n\n"
        f"⏰ پایان زمان بررسی: "
        f"<code>{order['expires_at']}</code>"
    )


async def send_order_to_admins(
    order_id: int,
):
    order = get_order(order_id)

    if order is None:
        return

    admin_text = order_admin_caption(order)

    for admin_id in admin_ids_for_notifications():
        try:
            if (
                order["proof_type"] == "photo"
                and order["proof_file_id"]
            ):
                await bot.send_photo(
                    chat_id=admin_id,
                    photo=order["proof_file_id"],
                    caption=admin_text,
                    parse_mode="HTML",
                    reply_markup=admin_order_keyboard(
                        order_id
                    ),
                )
            else:
                await bot.send_message(
                    chat_id=admin_id,
                    text=admin_text,
                    parse_mode="HTML",
                    reply_markup=admin_order_keyboard(
                        order_id
                    ),
                )

        except Exception as error:
            print(
                "خطا در ارسال رسید برای ادمین:",
                error,
            )


# =========================================================
# بک‌آپ دیتابیس
# =========================================================

def create_database_backup() -> Path:
    """
    یک نسخه امن و سازگار از دیتابیس در حال اجرا می‌سازد
    (با sqlite backup API، بدون قفل کردن یا خراب کردن دیتابیس
    اصلی حتی در حین نوشتن هم‌زمان).
    """

    if not DATABASE_FILE.exists():
        return None
    # Store backups next to the database so they live on the persistent
    # volume on Railway (and survive redeploy) instead of inside the app
    # tree, which is ephemeral.
    backup_dir = DATABASE_FILE.parent / "backups"
    backup_dir.mkdir(exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backup_dir / f"bot_backup_{timestamp}.db"

    source = sqlite3.connect(str(DATABASE_FILE))
    destination = sqlite3.connect(str(backup_path))

    with destination:
        source.backup(destination)

    source.close()
    destination.close()

    prune_database_backups(backup_dir)

    return backup_path


def prune_database_backups(backup_dir: Path, keep: int = 48) -> int:
    """فقط آخرین `keep` بک‌آپ را نگه می‌دارد تا دیسک پر نشود."""

    try:
        backups = sorted(
            (path for path in backup_dir.glob("bot_backup_*.db") if path.is_file()),
            key=lambda path: path.stat().st_mtime,
        )
    except OSError:
        return 0

    removed = 0
    for path in backups[:-keep] if keep > 0 else backups:
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


async def send_backup_to_admins(caption: str):
    try:
        backup_path = create_database_backup()

    except Exception as error:
        print(
            "خطا در ساخت بک‌آپ دیتابیس:",
            error,
        )

        for admin_id in admin_ids_for_notifications():
            try:
                await bot.send_message(
                    admin_id,
                    "❌ خطا در ساخت بک‌آپ دیتابیس. "
                    "لاگ سرور را بررسی کن.",
                )
            except Exception:
                pass

        return

    backup_file = FSInputFile(backup_path)

    backup_size_kb = max(
        1,
        int(backup_path.stat().st_size / 1024),
    )

    for admin_id in admin_ids_for_notifications():
        try:
            await bot.send_document(
                chat_id=admin_id,
                document=backup_file,
                caption=caption
                + f"\n📦 حجم فایل: <b>{backup_size_kb:,}</b> کیلوبایت",
                parse_mode="HTML",
            )
        except Exception as error:
            print(
                "خطا در ارسال بک‌آپ به ادمین:",
                error,
            )
            break


def backup_caption(stamp: str, interval_hours: int) -> str:
    """The caption under an automatic backup file: the schedule in plain words."""
    if interval_hours % 24 == 0:
        days = interval_hours // 24
        schedule = "هر روز یک‌بار" if days == 1 else f"هر {fa_number(days)} روز یک‌بار"
    else:
        schedule = f"هر {fa_number(interval_hours)} ساعت"
    return (
        "💾 <b>بک‌آپ خودکار دیتابیس</b>\n\n"
        f"🕐 زمان: {stamp}\n"
        f"🔄 {schedule}"
    )


async def backup_worker():
    while True:
        await asyncio.sleep(
            BACKUP_INTERVAL_HOURS * 3600
        )

        await send_backup_to_admins(backup_caption(now_text(), BACKUP_INTERVAL_HOURS))


# =========================================================
# تایید خودکار سفارش‌ها
# =========================================================

async def auto_approve_worker():
    while True:
        try:
            try:
                _c = get_db()
                try:
                    discounts_mod._cleanup_stale_reservations_in_tx(_c, now_text())
                    _c.commit()
                finally:
                    _c.close()
            except Exception as _disc_err:
                print("Discount stale cleanup error:", _disc_err, flush=True)
            requeued = requeue_stale_provisioning_orders()
            if requeued:
                print(f"Requeued {requeued} stuck provisioning order(s) for admin review.", flush=True)
                await notify_admins(
                    f"♻️ {requeued} سفارش که موقع ساخت در پنل گیر کرده بود، دوباره به صف بررسی ادمین برگشت.",
                )
            expired_orders = get_expired_orders()

            for item in expired_orders:
                order_id = item["id"]
                order = get_order(order_id)
                if order is None:
                    continue

                if order["category_id"] is not None:
                    try:
                        result = await approve_xui_order(
                            order_id=order_id,
                            approved_by=0,
                        )
                    except Exception as error:
                        print("خطا در تأیید خودکار پنلی:", error)
                        continue
                else:
                    result = approve_order(
                        order_id=order_id,
                        approved_by=0,
                    )

                if not result["success"]:
                    continue

                try:
                    await send_product_to_user(
                        result
                    )

                    await bot.send_message(
                        result["telegram_id"],
                        "⏱ چون رسید تا پایان زمان تعیین‌شده بررسی نشد، "
                        "سفارش شما به‌صورت خودکار تأیید شد.",
                    )

                except Exception as error:
                    print(
                        "خطا در ارسال سفارش خودکار:",
                        error,
                    )

                for admin_id in admin_ids_for_notifications():
                    try:
                        await bot.send_message(
                            admin_id,
                            f"⏱ سفارش شماره "
                            f"<code>{order_id}</code> "
                            "به‌صورت خودکار تأیید شد.",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass

            expired_topups = get_expired_topups()

            for item in expired_topups:
                topup_id = item["id"]

                result = approve_topup(
                    topup_id=topup_id,
                    approved_by=0,
                )

                if not result["success"]:
                    continue

                try:
                    await bot.send_message(
                        result["telegram_id"],
                        "⏱ چون رسید تا پایان زمان تعیین‌شده بررسی نشد، "
                        "شارژ کیف پول شما به‌صورت خودکار تأیید شد.\n\n"
                        f"💰 مبلغ: "
                        f"<b>{result['amount']:,.0f}</b> تومان\n"
                        f"👛 موجودی جدید: "
                        f"<b>{result['new_balance']:,.0f}</b> تومان",
                        parse_mode="HTML",
                        reply_markup=get_main_keyboard(),
                    )

                except Exception as error:
                    print(
                        "خطا در ارسال شارژ خودکار:",
                        error,
                    )

                for admin_id in admin_ids_for_notifications():
                    try:
                        await bot.send_message(
                            admin_id,
                            f"⏱ درخواست شارژ شماره "
                            f"<code>{topup_id}</code> "
                            "به‌صورت خودکار تأیید شد.",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass

        except Exception as error:
            print(
                "خطا در worker تأیید خودکار:",
                error,
            )

        await asyncio.sleep(30)


# =========================================================
# میان‌افزار عضویت اجباری در کانال (چندکاناله + کش + fail-open)
# =========================================================

def _membership_prompt_text() -> str:
    return f"{tr('join_prompt_title')}\n\n{tr('join_prompt_body')}"


async def _continue_after_join(
    callback: CallbackQuery,
    state: FSMContext,
    action: str,
) -> None:
    """Resume the user's original action right after channel membership is verified."""
    try:
        await callback.message.delete()
    except Exception:
        pass

    await callback.answer(tr("join_verified_continue"))

    if action == "buy":
        actor = callback.from_user
        if actor:
            save_user(actor)
        products = get_products()
        if not products:
            await callback.message.answer(
                "در حال حاضر محصولی برای فروش وجود ندارد.",
                reply_markup=get_main_keyboard(),
            )
            return
        fixed = [item for item in products if not is_custom_plan(item)]
        if len(products) == 1 and len(fixed) == 1:
            await buy_product_for(actor, callback.message, fixed[0])
            return
        await callback.message.answer(
            "🛒 <b>یکی از محصولات زیر را انتخاب کن:</b>",
            reply_markup=products_keyboard(actor.id if actor else None),
            parse_mode="HTML",
        )
        return
    if action == "subs":
        await my_subscriptions_handler(callback.message, actor=callback.from_user)
        return
    if action == "trial":
        await free_trial_handler(callback.message, state, actor=callback.from_user)
        return
    if action == "account":
        await account_handler(callback.message, actor=callback.from_user)
        return
    if action == "tutorials":
        await tutorial_handler(callback.message, actor=callback.from_user)
        return
    if action == "discount":
        actor = callback.from_user
        if actor:
            conn = get_db()
            try:
                pending = conn.execute(
                    "SELECT id FROM orders WHERE telegram_id = ? AND status = 'pending_payment' ORDER BY id DESC LIMIT 1",
                    (actor.id,),
                ).fetchone()
            finally:
                conn.close()
            if pending:
                oid = int(pending["id"])
                await state.set_state(UserStates.waiting_discount_code)
                await state.update_data(discount_order_id=oid)
                cancel_kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text=tr("discount_btn_cancel"), callback_data=f"cancel_discount:{oid}")]
                    ]
                )
                await callback.message.answer(tr("discount_prompt"), reply_markup=cancel_kb, parse_mode="HTML")
                return
        await callback.message.answer(
            "ابتدا محصولی را برای خرید انتخاب کن و در صفحه روش پرداخت کد تخفیف را وارد کن.",
            reply_markup=products_keyboard(actor.id if actor else None),
        )
        return
    if action.startswith("bp:"):
        try:
            product_id = int(action.split(":", 1)[1])
        except ValueError:
            product_id = 0
        if product_id > 0:
            product = get_product(product_id)
            if product and dict(product).get("active"):
                await buy_product_for(callback.from_user, callback.message, dict(product))
                return
    if action.startswith("cc:"):
        try:
            plan_id = int(action.split(":", 1)[1])
        except ValueError:
            plan_id = 0
        if plan_id > 0:
            plan = get_product(plan_id)
            if plan:
                plan_dict = dict(plan)
                if is_custom_plan(plan_dict) and custom_plan_is_complete(plan_dict):
                    if callback.from_user:
                        save_user(callback.from_user)
                    await state.clear()
                    await state.set_state(CustomConfigStates.waiting_volume)
                    await state.update_data(custom_plan_id=plan_dict["id"])
                    await callback.message.answer(
                        "🧩 <b>کانفیگ دلخواه</b>\n\n"
                        f"قیمت: هر گیگ <b>{fa_number(plan_dict['price_per_gb'])}</b> تومان\n"
                        f"حجم می‌تواند بین <b>{fa_number(plan_dict['volume_gb'])}</b> تا <b>{fa_number(plan_dict['max_volume_gb'])}</b> گیگ باشد.\n\n"
                        "📊 حجم موردنظر را برحسب گیگ بفرست.\n"
                        "مثال: 20",
                        reply_markup=cancel_keyboard,
                        parse_mode="HTML",
                    )
                    return

    first_name = (callback.from_user.first_name or "") if callback.from_user else ""
    text = welcome_text(first_name)
    if callback.from_user and is_admin(callback.from_user.id):
        text += "\n\n🛠 پنل مدیریت: /admin"
    await callback.message.answer(
        text,
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
    )


@dp.message.outer_middleware()
async def membership_message_middleware(handler, event: Message, data):
    if not event.from_user:
        return await handler(event, data)

    if is_admin(event.from_user.id):
        return await handler(event, data)

    if event.text and event.text.startswith("/start"):
        return await handler(event, data)

    # Allow users who are currently typing a discount code to get exact validation feedback
    raw_state = data.get("raw_state")
    if raw_state == UserStates.waiting_discount_code.state:
        return await handler(event, data)

    check = await check_user_required_channels(event.from_user.id)
    if check.passed:
        return await handler(event, data)

    next_action = resolve_message_action(event.text)
    await event.answer(
        _membership_prompt_text(),
        reply_markup=join_channel_keyboard(check.missing_channels, next_action=next_action),
        parse_mode="HTML",
    )
    return


@dp.callback_query.outer_middleware()
async def membership_callback_middleware(
    handler, event: CallbackQuery, data
):
    if not event.from_user:
        return await handler(event, data)

    if is_admin(event.from_user.id):
        return await handler(event, data)

    if event.data and (event.data == "check_join" or event.data.startswith("check_join:")):
        return await handler(event, data)

    check = await check_user_required_channels(event.from_user.id)
    if check.passed:
        return await handler(event, data)

    next_action = resolve_callback_action(event.data)
    if event.message:
        try:
            await event.message.answer(
                _membership_prompt_text(),
                reply_markup=join_channel_keyboard(check.missing_channels, next_action=next_action),
                parse_mode="HTML",
            )
        except Exception:
            pass
    await event.answer(
        tr("join_still_missing"),
        show_alert=True,
    )
    return


@dp.callback_query(F.data.startswith("check_join"))
async def check_join_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    next_action = resolve_callback_action(callback.data)
    check = await check_user_required_channels(callback.from_user.id, force=True)
    if check.passed:
        await _continue_after_join(callback, state, next_action)
        return

    # Update the inline keyboard so channels already joined disappear
    try:
        await callback.message.edit_reply_markup(
            reply_markup=join_channel_keyboard(check.missing_channels, next_action=next_action)
        )
    except Exception:
        pass
    await callback.answer(
        tr("join_still_missing"),
        show_alert=True,
    )


# =========================================================
# شروع ربات
# =========================================================

@dp.message(CommandStart())
async def start_handler(
    message: Message,
    state: FSMContext,
):
    await state.clear()
    save_user(message.from_user)

    if not is_admin(message.from_user.id):
        check = await check_user_required_channels(message.from_user.id)
        if not check.passed:
            await message.answer(
                _membership_prompt_text(),
                reply_markup=join_channel_keyboard(check.missing_channels, next_action="start"),
                parse_mode="HTML",
            )
            return

    # Everyone sees the shop, including admins: they need to see what customers see.
    text = welcome_text(message.from_user.first_name or "")
    if is_admin(message.from_user.id):
        text += "\n\n🛠 پنل مدیریت: /admin"
    await message.answer(text, reply_markup=get_main_keyboard(), parse_mode="HTML")


@dp.message(Command("help"))
async def help_handler(message: Message, state: FSMContext):
    await state.clear()
    save_user(message.from_user)
    text = help_text()
    if is_admin(message.from_user.id):
        text += "\n\n🛠 مدیریت: /admin"
    await message.answer(text, reply_markup=get_main_keyboard(), parse_mode="HTML")


# =========================================================
# پنل ادمین
# =========================================================

@dp.message(Command("admin"))
async def admin_handler(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        await message.answer(
            "⛔ شما دسترسی ادمین ندارید."
        )
        return

    await state.clear()

    await message.answer(
        f"🛠 پنل مدیریت {brand_name()}\n{auto_approve_mode_text()}",
        reply_markup=admin_keyboard,
    )


@dp.message(F.text == "🔙 خروج")
async def exit_admin_handler(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    await state.clear()

    await message.answer(
        "از پنل مدیریت خارج شدی.",
        reply_markup=get_main_keyboard(),
    )


@dp.message(F.text == "⚙️ بیشتر")
async def admin_more_handler(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer("⚙️ ابزارهای بیشتر", reply_markup=admin_more_keyboard)


@dp.message(F.text == "🔙 پنل مدیریت")
async def admin_back_to_main_handler(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(f"🛠 پنل مدیریت {brand_name()}\n{auto_approve_mode_text()}", reply_markup=admin_keyboard)


@dp.message(F.text == "❌ لغو")
async def cancel_handler(
    message: Message,
    state: FSMContext,
):
    await state.clear()

    keyboard = (
        admin_keyboard
        if is_admin(message.from_user.id)
        else main_keyboard
    )

    await message.answer(
        "عملیات لغو شد.",
        reply_markup=keyboard,
    )


# =========================================================
# ساخت محصول
# =========================================================

@dp.callback_query(F.data == "product_management")
async def product_management_callback(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text("🛍 <b>مدیریت محصولات</b>", reply_markup=product_management_keyboard(), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "product_delete_list")
async def product_delete_list_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    products = get_products()
    if not products:
        await callback.answer("محصول فعالی وجود ندارد.", show_alert=True)
        return
    await callback.message.edit_text("محصولی را برای حذف/غیرفعال‌کردن انتخاب کن:", reply_markup=product_delete_keyboard())
    await callback.answer()


@dp.callback_query(F.data.startswith("product_delete:"))
async def product_delete_callback(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    product_id = int(callback.data.split(":")[1])
    product = get_product(product_id)
    if product is None:
        await callback.answer("محصول پیدا نشد.", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚠️ محصول «{html.escape(product['name'])}» غیرفعال شود؟\n\n"
        "پس از آن برای کاربران نمایش داده نمی‌شود و سفارش جدید برایش ساخته نمی‌شود.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ بله، غیرفعال شود", callback_data=f"product_delete_confirm:{product_id}")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="product_delete_list")],
        ]), parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("product_delete_confirm:"))
async def product_delete_confirm_callback(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    product_id = int(callback.data.split(":")[1])
    connection = get_db()
    cursor = connection.execute(
        "UPDATE products SET active = 0, category_id = NULL, name_key = name || '##deleted##' || id WHERE id = ? AND active = 1",
        (product_id,),
    )
    connection.commit()
    connection.close()
    if cursor.rowcount == 0:
        await callback.answer("محصول پیدا نشد یا قبلاً غیرفعال شده است.", show_alert=True)
        return
    await callback.message.edit_text("✅ محصول غیرفعال شد.", reply_markup=product_management_keyboard())
    await callback.answer("محصول غیرفعال شد.")


@dp.callback_query(F.data == "product_create")
async def product_create_callback(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    await callback.answer()
    await create_product_start(callback.message, state, callback.from_user.id)


@dp.callback_query(F.data == "product_report")
async def product_report_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    await callback.answer()
    await products_report(callback.message, actor_id=callback.from_user.id)


@dp.callback_query(F.data == "product_edit_list")
async def product_edit_list_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True); return
    products = get_products()
    if not products:
        await callback.answer("محصول فعالی وجود ندارد.", show_alert=True); return
    await callback.message.edit_text("محصولی را برای ویرایش Config انتخاب کن:", reply_markup=product_edit_keyboard())
    await callback.answer()


@dp.callback_query(F.data.startswith("product_edit:"))
async def product_edit_callback(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True); return
    try: product_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("شناسه محصول نامعتبر است.", show_alert=True); return
    product = get_product(product_id)
    if product is None or is_custom_plan(product):
        await callback.answer(
            "محصول فعال پیدا نشد." if product is None else
            "کانفیگ دلخواه از ربات ویرایش نمی‌شود؛ از وب‌پنل، بخش محصولات، ✏️ ویرایش را بزن.",
            show_alert=True,
        ); return
    await state.clear(); await state.update_data(edit_product_id=product_id, edit_product_category_id=product["category_id"])
    await state.set_state(AdminStates.waiting_product_edit_name)
    await callback.message.answer(f"نام جدید محصول را بفرست. مقدار فعلی: {html.escape(product['name'])}", reply_markup=cancel_keyboard, parse_mode="HTML")
    await callback.answer()


@dp.message(AdminStates.waiting_product_edit_name)
async def receive_product_edit_name(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    name = (message.text or "").strip()
    if name == "❌ لغو":
        await state.clear()
        await message.answer("لغو شد؛ تغییری ذخیره نشد.", reply_markup=admin_more_keyboard)
        return
    if not name: await message.answer("نام نمی‌تواند خالی باشد."); return
    await state.update_data(edit_product_name=name); await state.set_state(AdminStates.waiting_product_edit_days)
    await message.answer("مدت جدید را برحسب روز بفرست:", reply_markup=cancel_keyboard)


@dp.message(AdminStates.waiting_product_edit_days)
async def receive_product_edit_days(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    value = (message.text or "").strip()
    if not value.isdigit() or int(value) <= 0: await message.answer("مدت باید عدد صحیح بیشتر از صفر باشد."); return
    await state.update_data(edit_product_days=int(value)); await state.set_state(AdminStates.waiting_product_edit_volume)
    await message.answer("حجم جدید را برحسب GB بفرست:", reply_markup=cancel_keyboard)


@dp.message(AdminStates.waiting_product_edit_volume)
async def receive_product_edit_volume(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    try: volume = float((message.text or "").strip().replace(",", ""))
    except ValueError: await message.answer("حجم واردشده معتبر نیست."); return
    if volume <= 0: await message.answer("حجم باید بیشتر از صفر باشد."); return
    await state.update_data(edit_product_volume=volume); await state.set_state(AdminStates.waiting_product_edit_price)
    await message.answer("قیمت جدید را برحسب تومان بفرست:", reply_markup=cancel_keyboard)


@dp.message(AdminStates.waiting_product_edit_price)
async def receive_product_edit_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    try: price = float((message.text or "").strip().replace(",", ""))
    except ValueError: await message.answer("قیمت واردشده معتبر نیست."); return
    if price < 0: await message.answer("قیمت نمی‌تواند منفی باشد."); return
    data = await state.get_data(); categories = get_all_categories(active_only=True)
    if not categories: await state.clear(); await message.answer("هیچ مدل Inbound فعالی وجود ندارد.", reply_markup=admin_keyboard); return
    await state.update_data(edit_product_price=price); await state.set_state(AdminStates.waiting_product_edit_category)
    buttons = [[InlineKeyboardButton(text=f"🌐 {row['name']} ← پنل {row['panel_id']}", callback_data=f"product_edit_category:{row['id']}")] for row in categories]
    buttons.append([InlineKeyboardButton(text="❌ لغو", callback_data="close_message")])
    await message.answer("مدل Inbound جدید را انتخاب کن:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("product_edit_category:"))
async def product_edit_category_callback(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id): await callback.answer("دسترسی ندارید.", show_alert=True); return
    try: category_id = int(callback.data.split(":", 1)[1])
    except ValueError: await callback.answer("دسته نامعتبر است.", show_alert=True); return
    category = get_category_with_panel(category_id)
    if category is None or not category_inbound_ids(category): await callback.answer("مدل Inbound معتبر نیست.", show_alert=True); return
    data = await state.get_data()
    ok = update_product(data.get("edit_product_id"), data.get("edit_product_name"), data.get("edit_product_days"), data.get("edit_product_volume"), data.get("edit_product_price"), category_id)
    await state.clear()
    await callback.message.edit_text("✅ Config با موفقیت ویرایش شد." if ok else "❌ ویرایش انجام نشد؛ نام تکراری یا محصول نامعتبر است.", reply_markup=product_management_keyboard())
    await callback.answer()


@dp.callback_query(F.data == "product_stock")
async def product_stock_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    await callback.answer()
    await add_stock_start(callback.message, actor_id=callback.from_user.id)


@dp.callback_query(F.data == "admin_back")
async def admin_back_callback(callback: CallbackQuery):
    await callback.answer()
    await callback.message.answer("پنل مدیریت:", reply_markup=admin_keyboard)


@dp.message(F.text == "🛍 محصولات")
async def product_management_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "🛍 <b>مدیریت محصولات</b>\n\n"
        "محصولات پنلی موجودی دستی ندارند. همه محصولات از پنل ساخته می‌شوند.",
        reply_markup=product_management_keyboard(),
        parse_mode="HTML",
    )


async def create_product_start(
    message: Message,
    state: FSMContext,
    user_id: int | None = None,
):
    actor_id = user_id if user_id is not None else message.from_user.id
    if not is_admin(actor_id):
        return

    await state.set_state(
        AdminStates.waiting_product_name
    )

    await message.answer(
        "نام محصول را ارسال کن:",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminStates.waiting_product_name)
async def receive_product_name(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    name = message.text.strip()

    if not name:
        await message.answer(
            "نام محصول نمی‌تواند خالی باشد."
        )
        return

    await state.update_data(
        product_name=name
    )

    await state.set_state(
        AdminStates.waiting_product_days
    )

    await message.answer(
        "مدت اشتراک را برحسب روز بفرست.\n"
        "مثال: 30",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminStates.waiting_product_days)
async def receive_product_days(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    value = message.text.strip()

    if not value.isdigit() or int(value) <= 0:
        await message.answer(
            "مدت باید عدد صحیح بیشتر از صفر باشد."
        )
        return

    await state.update_data(
        product_days=int(value)
    )

    await state.set_state(
        AdminStates.waiting_product_volume
    )

    await message.answer(
        "حجم اشتراک را برحسب GB بفرست.\n"
        "مثال: 100",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminStates.waiting_product_volume)
async def receive_product_volume(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    value = message.text.strip().replace(
        ",",
        "",
    )

    try:
        volume = Decimal(value)
    except InvalidOperation:
        await message.answer(
            "حجم واردشده معتبر نیست."
        )
        return

    if volume <= 0:
        await message.answer(
            "حجم باید بیشتر از صفر باشد."
        )
        return

    await state.update_data(
        product_volume=float(volume)
    )

    await state.set_state(
        AdminStates.waiting_product_price
    )

    await message.answer(
        "قیمت را برحسب تومان بفرست.\n"
        "مثال: 150000",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminStates.waiting_product_price)
async def receive_product_price(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    value = message.text.strip().replace(
        ",",
        "",
    )

    try:
        price = Decimal(value)
    except InvalidOperation:
        await message.answer(
            "قیمت واردشده معتبر نیست."
        )
        return

    if price < 0:
        await message.answer(
            "قیمت نمی‌تواند منفی باشد."
        )
        return

    data = await state.get_data()
    await state.update_data(
        product_price=float(price)
    )
    categories = get_all_categories(active_only=True)
    if not categories:
        await state.clear()
        await message.answer(
            "❌ هنوز هیچ مدل Inbound در مدیریت پنل ساخته نشده است.\n"
            "ابتدا از مدیریت پنل‌ها یک دسته‌بندی بساز و Inboundها را انتخاب کن.",
            reply_markup=product_management_keyboard(),
        )
        return
    await state.set_state(AdminStates.waiting_product_category)
    buttons = [[InlineKeyboardButton(text=f"🌐 {row['name']} ← پنل {row['panel_id']}", callback_data=f"product_category:{row['id']}")] for row in categories]
    buttons.append([InlineKeyboardButton(text="❌ لغو", callback_data="close_message")])
    await message.answer(
        "محصول را به کدام مدل Inbound وصل کنم؟\n"
        "Inboundها قبلاً در بخش مدیریت پنل تنظیم شده‌اند.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("product_category:"))
async def product_category_callback(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    value = callback.data.split(":", 1)[1]
    category_id = int(value)
    category = get_category_with_panel(category_id)
    if category is None or not category_inbound_ids(category):
        await callback.answer("مدل Inbound معتبر نیست یا دیگر فعال نیست.", show_alert=True)
        return
    data = await state.get_data()
    product_id = create_product(
        name=data["product_name"],
        duration_days=data["product_days"],
        volume_gb=data["product_volume"],
        price=float(data["product_price"]),
        category_id=category_id,
    )
    await state.clear()
    if product_id is None:
        await callback.message.answer("❌ محصولی با این نام قبلاً وجود دارد.", reply_markup=admin_keyboard)
    else:
        kind = "اتصال‌داده‌شده به مدل Inbound"
        await callback.message.answer(
            f"✅ محصول {kind} با موفقیت ساخته شد.\n\n"
            f"🆔 شناسه محصول: {product_id}\n"
            f"🛍 نام: {html.escape(data['product_name'])}\n"
            f"⏳ مدت: {data['product_days']} روز\n"
            f"📊 حجم: {data['product_volume']} GB\n"
            f"💰 قیمت: {float(data['product_price']):,.0f} تومان",
            reply_markup=admin_keyboard,
            parse_mode="HTML",
        )
    await callback.answer()


@dp.message(AdminStates.waiting_product_category)
async def receive_product_category(message: Message, state: FSMContext):
    await message.answer("لطفاً یکی از دسته‌بندی‌های نمایش‌داده‌شده را انتخاب کن.")



# =========================================================
# افزودن موجودی
# =========================================================

@dp.message(F.text == "📦 افزودن موجودی")
async def add_stock_start(
    message: Message,
    actor_id: int | None = None,
):
    """`actor_id` is the admin who pressed; from a callback, message.from_user is the bot."""
    if not is_admin(actor_id if actor_id is not None else message.from_user.id):
        return

    products = get_products()

    if not products:
        await message.answer(
            "ابتدا باید یک محصول بسازی.",
            reply_markup=admin_keyboard,
        )
        return

    await message.answer(
        "محصول موردنظر را انتخاب کن:",
        reply_markup=admin_products_keyboard(),
    )


@dp.callback_query(F.data.startswith("stock_product:"))
async def stock_product_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    product_id = int(
        callback.data.split(":")[1]
    )

    product = get_product(product_id)

    if product is None:
        await callback.answer(
            "محصول پیدا نشد.",
            show_alert=True,
        )
        return

    if product["category_id"] is None:
        await state.clear()
        await callback.message.answer(
            "⚠️ این محصول قدیمیِ موجودی دستی است و دیگر قابل مدیریت نیست.\n"
            "محصول را از بخش مدیریت محصولات غیرفعال کن و یک محصول پنلی بساز.",
            reply_markup=admin_keyboard,
        )
        await callback.answer()
        return

    await state.clear()
    if is_custom_plan(product):
        await callback.message.answer(
            f"🧩 <b>{html.escape(product['name'])}</b> یک کانفیگ دلخواه است و موجودی دستی ندارد.\n"
            f"{custom_plan_rules_text(product)}\n"
            "برای تغییر آن از وب‌پنل، بخش محصولات، ✏️ ویرایش را بزن.",
            reply_markup=admin_keyboard,
            parse_mode="HTML",
        )
        await callback.answer()
        return
    try:
        panel_type = product["panel_type"]
    except (KeyError, IndexError):
        panel_type = "xui"
    panel_word = "پاسارگارد" if panel_type == "pasarguard" else "3x-ui"
    await callback.message.answer(
        "🌐 این محصول پنلی است و موجودی دستی ندارد.\n"
        f"کلاینت هنگام پرداخت از پنل {panel_word} ساخته می‌شود.",
        reply_markup=admin_keyboard,
    )
    await callback.answer()
    return


@dp.message(AdminStates.waiting_stock_configs)
async def receive_stock_configs(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    if not message.text:
        await message.answer(
            "کانفیگ‌ها را به‌صورت متن ارسال کن."
        )
        return

    configs = list(
        dict.fromkeys(
            line.strip()
            for line in message.text.splitlines()
            if line.strip()
        )
    )

    data = await state.get_data()

    added, duplicate = add_configs(
        product_id=data["stock_product_id"],
        configs=configs,
    )

    current_stock = get_stock(
        data["stock_product_id"]
    )

    await state.clear()

    await message.answer(
        "✅ موجودی ثبت شد.\n\n"
        f"➕ اضافه‌شده: {added}\n"
        f"♻️ تکراری: {duplicate}\n"
        f"📦 موجودی فعلی: {current_stock}",
        reply_markup=admin_keyboard,
    )


# =========================================================
# افزودن موجودی تست رایگان
# =========================================================

def trial_settings_keyboard():
    categories = get_all_categories(active_only=True)
    buttons = [[InlineKeyboardButton(text=f"🌐 {category['name']}", callback_data=f"trial_category:{category['id']}")] for category in categories]
    buttons.append([InlineKeyboardButton(text="🚫 غیرفعال‌کردن تست پنلی", callback_data="trial_category:none")])
    buttons.append([InlineKeyboardButton(text="❌ بستن", callback_data="close_message")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def save_trial_settings(category_id: int | None, duration_days: int = 1, volume_gb: float = 1):
    connection = get_db()
    active = 1 if category_id is not None else 0
    connection.execute(
        """
        INSERT INTO trial_settings (id, category_id, duration_days, volume_gb, active, updated_at)
        VALUES (1, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET category_id=excluded.category_id,
            duration_days=excluded.duration_days, volume_gb=excluded.volume_gb,
            active=excluded.active, updated_at=excluded.updated_at
        """,
        (category_id, duration_days, volume_gb, active, now_text()),
    )
    connection.commit()
    connection.close()


@dp.message(F.text == "🧪 تست رایگان")
async def trial_panel_settings_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "⚙️ دسته‌بندی پنلی تست رایگان را انتخاب کن:",
        reply_markup=trial_settings_keyboard(),
    )


@dp.callback_query(F.data.startswith("trial_category:"))
async def trial_category_callback(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    value = callback.data.split(":", 1)[1]
    if value == "none":
        save_trial_settings(None)
        await state.clear()
        await callback.message.answer("✅ تست پنلی غیرفعال شد.", reply_markup=admin_keyboard)
        await callback.answer()
        return
    try:
        category_id = int(value)
    except ValueError:
        await callback.answer("دسته‌بندی معتبر نیست.", show_alert=True)
        return
    if get_category_with_panel(category_id) is None:
        await callback.answer("دسته‌بندی یا پنل فعال نیست.", show_alert=True)
        return
    await state.update_data(trial_category_id=category_id)
    await state.set_state(AdminStates.waiting_trial_days)
    await callback.message.answer("مدت تست را برحسب روز بفرست؛ مثال: 1", reply_markup=cancel_keyboard)
    await callback.answer()


@dp.message(AdminStates.waiting_trial_days)
async def receive_trial_days(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        days = int((message.text or "").strip())
    except ValueError:
        await message.answer("مدت باید عدد صحیح باشد.")
        return
    if days <= 0 or days > 365:
        await message.answer("مدت باید بین 1 تا 365 روز باشد.")
        return
    await state.update_data(trial_days=days)
    await state.set_state(AdminStates.waiting_trial_volume)
    await message.answer("حجم تست را برحسب GB بفرست؛ برای نامحدود 0 بفرست.", reply_markup=cancel_keyboard)


@dp.message(AdminStates.waiting_trial_volume)
async def receive_trial_volume(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        volume = float((message.text or "").strip().replace(",", "."))
    except ValueError:
        await message.answer("حجم باید عدد باشد.")
        return
    if volume < 0 or volume > 10000:
        await message.answer("حجم باید بین 0 تا 10000 GB باشد.")
        return
    data = await state.get_data()
    save_trial_settings(int(data["trial_category_id"]), int(data["trial_days"]), volume)
    await state.clear()
    await message.answer("✅ تست خودکار پنلی تنظیم شد.", reply_markup=admin_keyboard)



async def add_trial_stock_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    await state.set_state(
        AdminStates.waiting_trial_configs
    )

    await message.answer(
        "کانفیگ‌های تست رایگان را ارسال کن.\n\n"
        "هر کانفیگ باید در یک خط جدا باشد.",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminStates.waiting_trial_configs)
async def receive_trial_configs(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    if not message.text:
        await message.answer(
            "کانفیگ‌ها را به‌صورت متن ارسال کن."
        )
        return

    configs = list(
        dict.fromkeys(
            line.strip()
            for line in message.text.splitlines()
            if line.strip()
        )
    )

    added, duplicate = add_trial_configs(configs)

    current_stock = get_trial_stock()

    await state.clear()

    await message.answer(
        "✅ موجودی تست رایگان ثبت شد.\n\n"
        f"➕ اضافه‌شده: {added}\n"
        f"♻️ تکراری: {duplicate}\n"
        f"📦 موجودی فعلی تست: {current_stock}",
        reply_markup=admin_keyboard,
    )


# =========================================================
# بک‌آپ دستی دیتابیس
# =========================================================

@dp.message(F.text == "💾 بک‌آپ")
async def manual_backup_handler(
    message: Message,
):
    if not is_admin(message.from_user.id):
        return

    await message.answer(
        "⏳ در حال تهیه بک‌آپ...",
        reply_markup=admin_more_keyboard,
    )

    await send_backup_to_admins(
        "💾 <b>بک‌آپ دستی دیتابیس</b>\n\n"
        f"🕐 زمان: {now_text()}\n"
        f"👤 درخواست‌شده توسط: "
        f"<code>{message.from_user.id}</code>"
    )


# =========================================================
# مدیریت ادمین‌ها (فقط سوپرادمین‌ها)
# =========================================================

def set_trial_category_keyboard():
    return trial_settings_keyboard()


@dp.message(F.text == "🛡 ادمین‌ها")
async def admin_management_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    if not is_super_admin(message.from_user.id):
        await message.answer(
            "⛔ فقط سوپرادمین‌ها (ادمین‌های اصلی تنظیم‌شده "
            "در فایل .env) به این بخش دسترسی دارند.",
            reply_markup=admin_more_keyboard,
        )
        return

    await state.clear()

    admins = get_all_admins()

    text = "🛡 <b>مدیریت ادمین‌ها</b>\n\n"

    for admin in admins:
        icon = "👑" if admin["type"] == "super" else "🛡"
        role = "سوپرادمین" if admin["type"] == "super" else "ادمین"

        text += (
            f"{icon} <code>{admin['telegram_id']}</code> "
            f"({role})\n"
        )

    await message.answer(
        text,
        reply_markup=admin_management_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "admin_add_start")
async def admin_add_start_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(
            "فقط سوپرادمین‌ها می‌توانند ادمین اضافه کنند.",
            show_alert=True,
        )
        return

    await state.set_state(
        AdminStates.waiting_new_admin_id
    )

    await callback.message.answer(
        "🆔 آیدی عددی (<code>telegram_id</code>) کاربری "
        "که می‌خواهی ادمین شود را ارسال کن:",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )

    await callback.answer()


@dp.message(AdminStates.waiting_new_admin_id)
async def receive_new_admin_id(
    message: Message,
    state: FSMContext,
):
    if not is_super_admin(message.from_user.id):
        await state.clear()
        return

    value = message.text.strip() if message.text else ""

    if not value.isdigit():
        await message.answer(
            "آیدی باید یک عدد باشد. دوباره ارسال کن."
        )
        return

    new_admin_id = int(value)

    await state.clear()

    if is_admin(new_admin_id):
        await message.answer(
            "این کاربر همین الان هم ادمین است.",
            reply_markup=admin_more_keyboard,
        )
        return

    added = add_admin(
        telegram_id=new_admin_id,
        added_by=message.from_user.id,
    )

    if not added:
        await message.answer(
            "❌ خطا در افزودن ادمین.",
            reply_markup=admin_more_keyboard,
        )
        return

    await message.answer(
        f"✅ کاربر <code>{new_admin_id}</code> به عنوان "
        "ادمین اضافه شد.",
        reply_markup=admin_more_keyboard,
        parse_mode="HTML",
    )

    try:
        await bot.send_message(
            new_admin_id,
            "🎉 شما به عنوان ادمین ربات اضافه شدید.\n\n"
            "برای دسترسی به پنل مدیریت، دستور /admin را ارسال کن.",
        )
    except Exception as error:
        print(
            "خطا در اطلاع‌رسانی ادمین جدید:",
            error,
        )


@dp.callback_query(F.data == "admin_remove_start")
async def admin_remove_start_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_super_admin(callback.from_user.id):
        await callback.answer(
            "فقط سوپرادمین‌ها می‌توانند ادمین حذف کنند.",
            show_alert=True,
        )
        return

    await state.set_state(
        AdminStates.waiting_remove_admin_id
    )

    await callback.message.answer(
        "🆔 آیدی عددی ادمینی که می‌خواهی حذف کنی را ارسال کن.\n\n"
        "توجه: سوپرادمین‌های تنظیم‌شده در .env از این طریق "
        "قابل حذف نیستند.",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )

    await callback.answer()


@dp.message(AdminStates.waiting_remove_admin_id)
async def receive_remove_admin_id(
    message: Message,
    state: FSMContext,
):
    if not is_super_admin(message.from_user.id):
        await state.clear()
        return

    value = message.text.strip() if message.text else ""

    if not value.isdigit():
        await message.answer(
            "آیدی باید یک عدد باشد. دوباره ارسال کن."
        )
        return

    target_id = int(value)

    await state.clear()

    if target_id in ADMIN_IDS:
        await message.answer(
            "⛔ این کاربر سوپرادمین است و از طریق ربات "
            "قابل حذف نیست. برای حذف باید از فایل .env "
            "اقدام کنی.",
            reply_markup=admin_more_keyboard,
        )
        return

    removed = remove_admin(target_id)

    if not removed:
        await message.answer(
            "این کاربر در لیست ادمین‌های اضافه‌شده نبود.",
            reply_markup=admin_more_keyboard,
        )
        return

    await message.answer(
        f"✅ دسترسی ادمین کاربر "
        f"<code>{target_id}</code> حذف شد.",
        reply_markup=admin_more_keyboard,
        parse_mode="HTML",
    )

    try:
        await bot.send_message(
            target_id,
            "⛔ دسترسی ادمین شما در ربات حذف شد.",
        )
    except Exception:
        pass


@dp.message(F.text == "🌐 پنل‌ها")
async def xui_management_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "🌐 <b>مدیریت پنل‌ها و دسته‌بندی‌های VPN</b>",
        reply_markup=panel_management_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "xui_management")
async def xui_management_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    await callback.message.edit_text("🌐 <b>مدیریت پنل‌ها و دسته‌بندی‌های VPN</b>", reply_markup=panel_management_keyboard(), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "xui_panels")
async def xui_panels_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    await callback.message.answer(
        f"🌐 <b>پنل‌های VPN</b>\n\n"
        "برای مشاهده وضعیت آنلاین، روی نام هر پنل بزن:",
        reply_markup=xui_panels_keyboard(),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "xui_categories")
async def xui_categories_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    await callback.message.edit_text("🗂 <b>دسته‌بندی‌ها</b>", reply_markup=xui_categories_keyboard(), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "xui_panel_add")
async def xui_panel_add_callback(callback: CallbackQuery, state: FSMContext):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_panel_type)
    await callback.message.answer(
        "نوع پنل را انتخاب کن:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="3x-ui", callback_data="xui_panel_type:xui"),
             InlineKeyboardButton(text="PasarGuard", callback_data="xui_panel_type:pasarguard")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="cancel_flow")],
        ]),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("xui_panel_type:"))
async def xui_panel_type_callback(callback: CallbackQuery, state: FSMContext):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    panel_type = callback.data.split(":", 1)[1]
    if panel_type not in PANEL_TYPES:
        await callback.answer("نوع پنل معتبر نیست.", show_alert=True)
        return
    await state.update_data(panel_type=panel_type)
    await state.set_state(AdminStates.waiting_panel_name)
    await callback.message.answer("نام پنل را ارسال کن:", reply_markup=cancel_keyboard)
    await callback.answer()


@dp.message(AdminStates.waiting_panel_name)
async def receive_panel_name(message: Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        return
    name = (message.text or "").strip()
    if not name:
        await message.answer("نام پنل خالی است.")
        return
    await state.update_data(panel_name=name)
    await state.set_state(AdminStates.waiting_panel_url)
    await message.answer("آدرس کامل پنل را ارسال کن؛ مثال: https://vpn.example.com", reply_markup=cancel_keyboard)


@dp.message(AdminStates.waiting_panel_url)
async def receive_panel_url(message: Message, state: FSMContext):
    url = normalize_xui_base_url(message.text or "")
    if not url.startswith(("http://", "https://")):
        await message.answer("آدرس باید با http:// یا https:// شروع شود.")
        return
    await state.update_data(panel_url=url)
    if (await state.get_data()).get("panel_type") == "pasarguard":
        # PasarGuard returns each user's own subscription link; there is no template to ask for.
        await state.set_state(AdminStates.waiting_panel_token)
        await message.answer("API Key پنل را ارسال کن (با pg_key_ شروع می‌شود). این پیام بعد از دریافت حذف می‌شود.", reply_markup=cancel_keyboard)
        return
    await state.set_state(AdminStates.waiting_panel_subscription_url)
    await message.answer(
        "لینک Subscription نمونه همین پنل را ارسال کن تا برای هر کاربر لینک اشتراک ساخته شود.\n"
        "مثال: https://domain:2096/sub/OLD_TOKEN\n\n"
        "اگر پنل لینک Subscription ندارد، «ندارم» را ارسال کن.",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminStates.waiting_panel_subscription_url)
async def receive_panel_subscription_url(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if value.lower() in {"ندارم", "نداره", "none", "no"}:
        await message.answer(
            "برای محصولات پنلی باید لینک Subscription نمونه وارد شود؛ "
            "مثال: https://sub.example.com:2096/sub/OLD_TOKEN"
        )
        return
    if not value.startswith(("http://", "https://")):
        await message.answer("لینک باید با http:// یا https:// شروع شود.")
        return
    await state.update_data(panel_subscription_url=value)
    await state.set_state(AdminStates.waiting_panel_token)
    await message.answer("API Token پنل را ارسال کن. این پیام بعد از دریافت حذف می‌شود.", reply_markup=cancel_keyboard)


@dp.message(AdminStates.waiting_panel_token)
async def receive_panel_token(message: Message, state: FSMContext):
    token = (message.text or "").strip()
    data = await state.get_data()
    if not token or len(token) < 8:
        await message.answer("API Token معتبر نیست.")
        return
    try:
        await message.delete()
    except Exception:
        pass
    await message.answer("⏳ توکن دریافت شد؛ در حال تست اتصال و ثبت پنل...")
    try:
        # The type must travel with the credentials: without it the factory builds the
        # 3x-ui client, the pre-save connection test fails for PasarGuard, and nothing is saved.
        inbounds = await panel_client({"base_url": data["panel_url"], "api_token": token, "panel_type": data.get("panel_type", "xui")}).list_inbounds()
    except XUIError as error:
        await message.answer(f"❌ تست اتصال پنل ناموفق بود: {error}")
        return
    panel_id = create_xui_panel(
        data["panel_name"], data["panel_url"], token,
        data.get("panel_subscription_url"), panel_type=data.get("panel_type", "xui"),
    )
    await state.clear()
    if panel_id is None:
        await message.answer("❌ پنلی با این نام قبلاً ثبت شده است.", reply_markup=admin_keyboard)
        return
    await message.answer(
        "✅ پنل با موفقیت ثبت و تست شد.\n"
        + (f"📋 گروه‌های قابل استفاده: {len(inbounds)}" if data.get("panel_type") == "pasarguard" else f"📋 تعداد inboundهای قابل استفاده: {len(inbounds)}"),
        reply_markup=admin_keyboard,
    )


@dp.callback_query(F.data == "xui_category_add")
async def xui_category_add_callback(callback: CallbackQuery, state: FSMContext):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    if not get_all_xui_panels(active_only=True):
        await callback.answer("ابتدا یک پنل ثبت کن.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_category_name)
    await callback.message.answer("نام دسته‌بندی را ارسال کن؛ مثال: VIP ایران", reply_markup=cancel_keyboard)
    await callback.answer()


@dp.message(AdminStates.waiting_category_name)
async def receive_category_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not name:
        await message.answer("نام دسته‌بندی خالی است.")
        return
    await state.update_data(category_name=name)
    await state.set_state(AdminStates.waiting_category_panel)
    await message.answer("پنل این دسته‌بندی را انتخاب کن:", reply_markup=xui_panel_select_keyboard())


@dp.callback_query(F.data.startswith("xui_category_panel:"))
async def xui_category_panel_callback(callback: CallbackQuery, state: FSMContext):
    panel_id = int(callback.data.split(":")[1])
    panel = get_xui_panel(panel_id)
    if panel is None:
        await callback.answer("پنل پیدا نشد.", show_alert=True)
        return
    try:
        inbounds = await panel_client(panel).list_inbounds()
    except XUIError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await state.update_data(category_panel_id=panel_id, category_inbounds=inbounds, selected_inbounds=[])
    await state.set_state(AdminStates.waiting_category_inbounds)
    what = "گروه" if panel_type_of(panel) == "pasarguard" else "inbound"
    await callback.message.answer(f"یک یا چند {what} را انتخاب کن:", reply_markup=xui_inbounds_keyboard(inbounds))
    await callback.answer()


@dp.callback_query(AdminStates.waiting_category_inbounds, F.data.startswith("xui_inbound_toggle:"))
async def xui_inbound_toggle_callback(callback: CallbackQuery, state: FSMContext):
    inbound_id = int(callback.data.split(":")[1])
    data = await state.get_data()
    selected = list(data.get("selected_inbounds", []))
    if inbound_id in selected:
        selected.remove(inbound_id)
    else:
        selected.append(inbound_id)
    await state.update_data(selected_inbounds=selected)
    await callback.message.edit_reply_markup(reply_markup=xui_inbounds_keyboard(data.get("category_inbounds", []), selected))
    await callback.answer()


@dp.callback_query(AdminStates.waiting_category_inbounds, F.data == "xui_category_save")
async def xui_category_save_callback(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected = data.get("selected_inbounds", [])
    if not selected:
        await callback.answer("حداقل یک inbound انتخاب کن.", show_alert=True)
        return
    category_id = create_category(data["category_name"], data["category_panel_id"], selected)
    await state.clear()
    if category_id is None:
        await callback.message.answer("❌ دسته‌بندی با این نام قبلاً ثبت شده است.", reply_markup=admin_keyboard)
    else:
        await callback.message.answer(f"✅ دسته‌بندی با شناسه {category_id} ساخته شد.", reply_markup=admin_keyboard)
    await callback.answer()




@dp.callback_query(F.data == "cancel_flow")
async def cancel_flow_callback(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback.message.edit_text("لغو شد.")
    except Exception:
        pass
    await callback.answer()


@dp.callback_query(F.data == "noop")
async def noop_callback(callback: CallbackQuery):
    await callback.answer()


@dp.callback_query(F.data.startswith("xui_category_delete:"))
async def xui_category_delete_callback(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    category_id = int(callback.data.split(":")[1])
    category = get_category(category_id)
    if category is None:
        await callback.answer("دسته‌بندی پیدا نشد.", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚠️ آیا دسته‌بندی «{html.escape(category['name'])}» حذف شود؟\n\n"
        "اتصال این دسته‌بندی به inboundها نیز حذف می‌شود؛ خود inboundهای پنل حذف نمی‌شوند.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ بله، حذف شود", callback_data=f"xui_category_delete_confirm:{category_id}")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="xui_categories")],
        ]),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("xui_category_delete_confirm:"))
async def xui_category_delete_confirm_callback(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    category_id = int(callback.data.split(":")[1])
    deleted, result = delete_category(category_id)
    if not deleted:
        await callback.answer(result, show_alert=True)
        return
    await callback.message.edit_text(result, reply_markup=xui_categories_keyboard())
    await callback.answer("دسته‌بندی حذف شد.")


@dp.callback_query(F.data.startswith("xui_panel_view:"))
async def xui_panel_view_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    panel_id = int(callback.data.split(":")[1])
    panel = get_xui_panel(panel_id)
    if panel is None:
        await callback.answer("پنل پیدا نشد.", show_alert=True)
        return
    try:
        server_status = await panel_client(panel).get_server_status()
        status_text = "✅ <b>وضعیت اتصال: آنلاین</b>\n" + format_server_status(server_status)
    except XUIError as error:
        status_text = f"❌ <b>وضعیت اتصال: آفلاین/خطادار</b>\n{html.escape(str(error))}"
    try:
        inbounds = await panel_client(panel).list_inbounds()
        inbound_text = "\n".join(f"• {row['id']} — {row['remark']} ({row['protocol']}:{row['port']})" for row in inbounds)
        text = f"🌐 <b>{html.escape(panel['name'])}</b>\n\n{status_text}\n\n📡 Inboundها:\n{inbound_text or '—'}"
    except XUIError as error:
        text = f"🌐 <b>{html.escape(panel['name'])}</b>\n\n{status_text}\n\n❌ Inboundها دریافت نشد: {html.escape(str(error))}"
    await callback.message.edit_text(
        text + "\n\n🔗 لینک Sub نمونه: " + ("ثبت شده ✅" if panel["subscription_url"] else "ثبت نشده ❌"),
        reply_markup=xui_panel_options_keyboard(panel_id),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("xui_panel_delete:"))
async def xui_panel_delete_callback(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    panel_id = int(callback.data.split(":")[1])
    panel = get_xui_panel(panel_id)
    if panel is None:
        await callback.answer("پنل پیدا نشد.", show_alert=True)
        return
    await callback.message.edit_text(
        f"⚠️ آیا از حذف پنل «{html.escape(panel['name'])}» مطمئنی؟\n\n"
        "این کار اطلاعات پنل را از ربات حذف می‌کند؛ خود سرور و کلاینت‌های داخل آن حذف نمی‌شوند.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ بله، حذف شود", callback_data=f"xui_panel_delete_confirm:{panel_id}")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="xui_panels")],
        ]),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("xui_panel_delete_confirm:"))
async def xui_panel_delete_confirm_callback(callback: CallbackQuery):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    panel_id = int(callback.data.split(":")[1])
    deleted, result = delete_xui_panel(panel_id)
    if not deleted:
        await callback.answer(result, show_alert=True)
        return
    await callback.message.edit_text(result, reply_markup=xui_panels_keyboard())
    await callback.answer("پنل حذف شد.")


@dp.callback_query(F.data.startswith("xui_panel_suburl:"))
async def xui_panel_suburl_callback(callback: CallbackQuery, state: FSMContext):
    if not is_super_admin(callback.from_user.id):
        await callback.answer("فقط سوپرادمین مجاز است.", show_alert=True)
        return
    panel_id = int(callback.data.split(":")[1])
    await state.update_data(subscription_panel_id=panel_id)
    await state.set_state(AdminStates.waiting_panel_subscription_update)
    await callback.message.answer(
        "لینک Subscription نمونه جدید را ارسال کن؛ مثال:\n"
        "https://sub.example.com:2096/sub/OLD_TOKEN\n"
        "یا قالب https://domain/sub/{sub_id}",
        reply_markup=cancel_keyboard,
    )
    await callback.answer()


@dp.message(AdminStates.waiting_panel_subscription_update)
async def receive_panel_subscription_update(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not value.startswith(("http://", "https://")):
        await message.answer("لینک باید با http:// یا https:// شروع شود.")
        return
    data = await state.get_data()
    update_xui_panel_subscription_url(int(data["subscription_panel_id"]), value)
    await state.clear()
    await message.answer("✅ لینک Subscription پنل به‌روزرسانی شد.", reply_markup=admin_keyboard)


@dp.callback_query(F.data.startswith("xui_category_view:"))
async def xui_category_view_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("دسترسی ندارید.", show_alert=True)
        return
    category_id = int(callback.data.split(":")[1])
    category = get_category_with_panel(category_id)
    if category is None:
        await callback.answer("دسته‌بندی پیدا نشد.", show_alert=True)
        return
    inbound_ids = category_inbound_ids(category)
    await callback.message.answer(
        f"🗂 <b>{html.escape(category['name'])}</b>\n"
        f"🌐 پنل: {html.escape(category['panel_name'] or '—')}\n"
        f"📡 Inboundها: {', '.join(map(str, inbound_ids)) or '—'}",
        parse_mode="HTML",
    )
    await callback.answer()



@dp.message(F.text == "🎬 آموزش اتصال")
async def tutorial_admin_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    await state.clear()

    await message.answer(
        "🎬 <b>مدیریت آموزش اتصال</b>\n\n"
        "سیستم‌عامل موردنظر را انتخاب کن.\n"
        "✅ یعنی ویدیو ثبت شده، ⭕️ یعنی هنوز ثبت نشده:",
        reply_markup=admin_tutorial_os_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("admin_tut_os:"))
async def admin_tutorial_os_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    os_key = callback.data.split(":")[1]

    os_data = TUTORIAL_STRUCTURE.get(os_key)

    if os_data is None:
        await callback.answer(
            "سیستم‌عامل پیدا نشد.",
            show_alert=True,
        )
        return

    try:
        await callback.message.edit_text(
            f"🎬 <b>{os_data['label']}</b>\n\n"
            "کلاینتی که می‌خواهی ویدیویش را ثبت/تغییر دهی "
            "را انتخاب کن:",
            reply_markup=admin_tutorial_client_keyboard(os_key),
            parse_mode="HTML",
        )
    except Exception:
        pass

    await callback.answer()


@dp.callback_query(F.data == "admin_tut_back_os")
async def admin_tutorial_back_os_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    try:
        await callback.message.edit_text(
            "🎬 <b>مدیریت آموزش اتصال</b>\n\n"
            "سیستم‌عامل موردنظر را انتخاب کن.\n"
            "✅ یعنی ویدیو ثبت شده، ⭕️ یعنی هنوز ثبت نشده:",
            reply_markup=admin_tutorial_os_keyboard(),
            parse_mode="HTML",
        )
    except Exception:
        pass

    await callback.answer()


@dp.callback_query(F.data.startswith("admin_tut_client:"))
async def admin_tutorial_client_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    _, os_key, client_key = callback.data.split(":")

    os_data = TUTORIAL_STRUCTURE.get(os_key)

    if os_data is None or client_key not in os_data["clients"]:
        await callback.answer(
            "کلاینت پیدا نشد.",
            show_alert=True,
        )
        return

    client_label = os_data["clients"][client_key]

    await state.update_data(
        tutorial_os_key=os_key,
        tutorial_client_key=client_key,
    )

    await state.set_state(
        AdminStates.waiting_tutorial_video
    )

    existing = get_tutorial_video(os_key, client_key)

    status_text = (
        "🔁 در حال حاضر یک ویدیو برای این کلاینت ثبت شده "
        "و با ثبت لینک جدید جایگزین می‌شود.\n\n"
        if existing
        else ""
    )

    await callback.message.answer(
        f"🎬 <b>{os_data['label']} - {client_label}</b>\n\n"
        f"{status_text}"
        "ابتدا ویدیوی آموزشی را در کانال آپلود کن، سپس "
        "لینک همان پست را اینجا ارسال کن.\n\n"
        "مثال لینک:\n"
        "<code>https://t.me/mychannel/123</code>",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )

    await callback.answer()


@dp.message(AdminStates.waiting_tutorial_video)
async def receive_tutorial_video_link(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    if message.text == "❌ لغو":
        return

    if not message.text:
        await message.answer(
            "لطفاً لینک پست ویدیو در کانال را به‌صورت متن ارسال کن."
        )
        return

    data = await state.get_data()

    os_key = data.get("tutorial_os_key")
    client_key = data.get("tutorial_client_key")

    if not os_key or not client_key:
        await state.clear()

        await message.answer(
            "خطا: اطلاعات کلاینت پیدا نشد. دوباره تلاش کن.",
            reply_markup=admin_more_keyboard,
        )
        return

    parsed = parse_telegram_post_link(message.text)

    if parsed is None:
        await message.answer(
            "❌ لینک معتبر نیست.\n\n"
            "لینک باید شبیه یکی از این‌ها باشد:\n"
            "<code>https://t.me/mychannel/123</code>\n"
            "<code>https://t.me/c/1234567890/123</code>\n\n"
            "دوباره ارسال کن یا «❌ لغو» بزن.",
            parse_mode="HTML",
        )
        return

    chat_id, video_message_id = parsed

    # اعتبارسنجی: بررسی می‌کنیم ربات واقعاً به این پیام دسترسی دارد
    try:
        test_copy = await bot.copy_message(
            chat_id=message.from_user.id,
            from_chat_id=chat_id,
            message_id=video_message_id,
        )
    except Exception as error:
        print(
            "خطا در اعتبارسنجی لینک ویدیوی آموزشی:",
            error,
        )

        await message.answer(
            "❌ ربات نتوانست این پیام را از کانال بخواند.\n\n"
            "مطمئن شو:\n"
            "• ربات عضو (و ترجیحاً ادمین) کانال است\n"
            "• لینک درست کپی شده و پست حذف نشده است\n\n"
            "دوباره تلاش کن یا «❌ لغو» بزن."
        )
        return

    set_tutorial_video(
        os_key=os_key,
        client_key=client_key,
        chat_id=chat_id,
        message_id=video_message_id,
    )

    await state.clear()

    os_data = TUTORIAL_STRUCTURE[os_key]
    client_label = os_data["clients"][client_key]

    await message.answer(
        f"✅ ویدیوی آموزش «{os_data['label']} - "
        f"{client_label}» ثبت شد.\n\n"
        "پیام بالا برای تست به‌صورت پیش‌نمایش برایت ارسال شد.",
        reply_markup=admin_more_keyboard,
    )


@dp.message(F.text == "📊 گزارش محصولات")
async def products_report(
    message: Message,
    actor_id: int | None = None,
):
    """`actor_id` is the admin who pressed; from a callback, message.from_user is the bot."""
    if not is_admin(actor_id if actor_id is not None else message.from_user.id):
        return

    products = get_products()

    if not products:
        await message.answer(
            "محصولی ثبت نشده است.",
            reply_markup=admin_keyboard,
        )
        return

    text = "📊 <b>گزارش محصولات</b>\n\n"

    for product in products:
        text += (
            f"🆔 شناسه: <code>{product['id']}</code>\n"
            f"🛍 نام: <b>{html.escape(product['name'])}</b>\n"
        )
        if is_custom_plan(product):
            text += f"🧩 کانفیگ دلخواه — {custom_plan_rules_text(product)}\n"
            continue
        text += (
            f"⏳ مدت: {product['duration_days']} روز\n"
            f"📊 حجم: {product['volume_gb']} GB\n"
            f"💰 قیمت: {product['price']:,.0f} تومان\n"
        )

    text += (
        "🎁 <b>موجودی تست رایگان:</b> "
        f"{get_trial_stock()}\n"
    )

    await message.answer(
        text,
        reply_markup=admin_keyboard,
        parse_mode="HTML",
    )


@dp.message(F.text == "👥 کاربران")
async def user_management_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    await state.clear()

    keyboard, total = users_list_keyboard(page=0)

    if total == 0:
        await message.answer(
            "هنوز کاربری ثبت نشده است.",
            reply_markup=admin_keyboard,
        )
        return

    await message.answer(
        f"👥 <b>مدیریت کاربران</b>\n\n"
        f"تعداد کاربران ثبت‌شده: <b>{total}</b>\n\n"
        "روی هر کاربر بزن تا اطلاعات و گزینه‌های "
        "مدیریتش باز شود:",
        reply_markup=keyboard,
        parse_mode="HTML",
    )


def build_user_card_text(telegram_id: int):
    user = get_user(telegram_id)

    if user is None:
        return None

    username_text = (
        "@" + html.escape(user["username"])
        if user["username"]
        else "بدون یوزرنیم"
    )

    order_count = get_user_order_count(telegram_id)
    trial_used = has_claimed_trial(telegram_id)

    return (
        "👤 <b>اطلاعات کاربر</b>\n\n"
        f"🆔 آیدی: <code>{user['telegram_id']}</code>\n"
        f"👤 نام: "
        f"{html.escape(user['first_name'] or '')}\n"
        f"🔗 یوزرنیم: {username_text}\n"
        f"👛 موجودی کیف پول: "
        f"<b>{float(user['balance']):,.0f}</b> تومان\n"
        f"🧾 تعداد سفارش‌ها: {order_count}\n"
        f"🎁 تست رایگان: "
        f"{'استفاده شده' if trial_used else 'استفاده نشده'}\n"
        f"📅 عضویت: {user['created_at']}"
    )


async def show_user_card(message: Message, telegram_id: int, page: int = 0):
    text = build_user_card_text(telegram_id)

    if text is None:
        await message.answer(
            "کاربری با این آیدی پیدا نشد.",
            reply_markup=admin_keyboard,
        )
        return

    await message.answer(
        text,
        reply_markup=user_management_keyboard(telegram_id, page),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("users_list:"))
async def users_list_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    page = int(callback.data.split(":")[1])

    keyboard, total = users_list_keyboard(page=page)

    try:
        await callback.message.edit_text(
            f"👥 <b>مدیریت کاربران</b>\n\n"
            f"تعداد کاربران ثبت‌شده: <b>{total}</b>\n\n"
            "روی هر کاربر بزن تا اطلاعات و گزینه‌های "
            "مدیریتش باز شود:",
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    except Exception:
        pass

    await callback.answer()


@dp.callback_query(F.data.startswith("user_view:"))
async def user_view_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    _, telegram_id_str, page_str = callback.data.split(":")

    telegram_id = int(telegram_id_str)
    page = int(page_str)

    text = build_user_card_text(telegram_id)

    if text is None:
        await callback.answer(
            "کاربری با این آیدی پیدا نشد.",
            show_alert=True,
        )
        return

    try:
        await callback.message.edit_text(
            text,
            reply_markup=user_management_keyboard(
                telegram_id, page
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass

    await callback.answer()


@dp.callback_query(F.data == "users_search")
async def users_search_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    await state.set_state(
        AdminStates.waiting_user_search
    )

    await callback.message.answer(
        "آیدی عددی (<code>telegram_id</code>) کاربر "
        "موردنظر را ارسال کن:",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )

    await callback.answer()


@dp.message(AdminStates.waiting_user_search)
async def receive_user_search(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    value = message.text.strip() if message.text else ""

    if not value.isdigit():
        await message.answer(
            "آیدی باید یک عدد باشد. دوباره ارسال کن."
        )
        return

    await state.clear()

    await show_user_card(message, int(value))


# =========================================================
# دکمه‌های مدیریت یک کاربر (کیف پول / ریست تست)
# =========================================================

@dp.callback_query(F.data.startswith("balance_add:"))
async def balance_add_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    telegram_id = int(callback.data.split(":")[1])

    await state.update_data(
        balance_target_id=telegram_id,
        balance_mode="add",
    )

    await state.set_state(
        AdminStates.waiting_balance_amount
    )

    await callback.message.answer(
        f"مبلغی که می‌خواهی به کیف پول کاربر "
        f"<code>{telegram_id}</code> اضافه شود را "
        "به تومان ارسال کن:",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )

    await callback.answer()


@dp.callback_query(F.data.startswith("balance_sub:"))
async def balance_sub_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    telegram_id = int(callback.data.split(":")[1])

    await state.update_data(
        balance_target_id=telegram_id,
        balance_mode="sub",
    )

    await state.set_state(
        AdminStates.waiting_balance_amount
    )

    await callback.message.answer(
        f"مبلغی که می‌خواهی از کیف پول کاربر "
        f"<code>{telegram_id}</code> کم شود را "
        "به تومان ارسال کن:",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )

    await callback.answer()


@dp.message(AdminStates.waiting_balance_amount)
async def receive_balance_amount(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    value = (
        message.text.strip().replace(",", "")
        if message.text
        else ""
    )

    try:
        amount = Decimal(value)
    except InvalidOperation:
        await message.answer(
            "مبلغ واردشده معتبر نیست."
        )
        return

    if amount <= 0:
        await message.answer(
            "مبلغ باید بیشتر از صفر باشد."
        )
        return

    data = await state.get_data()

    telegram_id = data["balance_target_id"]
    mode = data["balance_mode"]

    signed_amount = (
        float(amount)
        if mode == "add"
        else -float(amount)
    )

    try:
        result = adjust_balance(
            telegram_id=telegram_id,
            amount=signed_amount,
            tx_type=(
                "admin_credit"
                if mode == "add"
                else "admin_debit"
            ),
            admin_id=message.from_user.id,
            note="تنظیم دستی توسط ادمین",
        )

    except Exception as error:
        print(
            "خطا هنگام تغییر موجودی کاربر:",
            error,
        )

        await state.clear()

        await message.answer(
            "خطایی رخ داد.",
            reply_markup=admin_keyboard,
        )
        return

    await state.clear()

    if not result["success"]:
        await message.answer(
            f"❌ {result['message']}",
            reply_markup=admin_keyboard,
        )
        return

    action_text = (
        "افزایش یافت" if mode == "add" else "کاهش یافت"
    )

    await message.answer(
        f"✅ موجودی کیف پول کاربر "
        f"<code>{telegram_id}</code> {action_text}.\n\n"
        f"👛 موجودی جدید: "
        f"<b>{result['new_balance']:,.0f}</b> تومان",
        reply_markup=admin_keyboard,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("reset_trial:"))
async def reset_trial_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "دسترسی ندارید.",
            show_alert=True,
        )
        return

    telegram_id = int(callback.data.split(":")[1])

    connection = get_db()

    cursor = connection.execute(
        """
        DELETE FROM trial_claims
        WHERE telegram_id = ?
        """,
        (telegram_id,),
    )

    connection.commit()
    connection.close()

    if cursor.rowcount == 0:
        await callback.answer(
            "این کاربر تست رایگان استفاده نکرده بود.",
            show_alert=True,
        )
        return

    await callback.message.answer(
        f"♻️ اکانت تست کاربر "
        f"<code>{telegram_id}</code> ریست شد.\n"
        "این کاربر می‌تواند دوباره تست رایگان دریافت کند.",
        parse_mode="HTML",
    )

    await callback.answer(
        "ریست شد."
    )


# =========================================================
# پیام همگانی
# =========================================================

@dp.message(F.text == "📢 پیام همگانی")
async def broadcast_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    await state.set_state(
        AdminStates.waiting_broadcast_message
    )

    await message.answer(
        "📢 پیامی که می‌خواهی برای همه کاربران ارسال شود "
        "را بفرست.\n\n"
        "می‌تواند متن، عکس یا هر نوع پیام دیگری باشد.",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminStates.waiting_broadcast_message)
async def receive_broadcast_message(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message.from_user.id):
        return

    if message.text == "❌ لغو":
        await state.clear()

        await message.answer(
            "ارسال پیام همگانی لغو شد.",
            reply_markup=admin_keyboard,
        )
        return

    await state.clear()

    users = get_users()

    await message.answer(
        f"⏳ در حال ارسال پیام برای "
        f"{len(users)} کاربر...",
        reply_markup=admin_keyboard,
    )

    sent = 0
    failed = 0

    for user in users:
        try:
            await message.copy_to(
                chat_id=user["telegram_id"]
            )
            sent += 1

        except Exception:
            failed += 1

        await asyncio.sleep(0.05)

    await message.answer(
        "📢 <b>نتیجه ارسال پیام همگانی</b>\n\n"
        f"✅ موفق: {sent}\n"
        f"❌ ناموفق: {failed}",
        reply_markup=admin_keyboard,
        parse_mode="HTML",
    )


# =========================================================
# خرید اشتراک توسط کاربر
# =========================================================

@dp.message(F.text == "🛒 خرید اشتراک")
async def buy_start(
    message: Message,
    actor=None,
):
    user = actor or message.from_user
    save_user(user)

    products = get_products()

    if not products:
        await message.answer(
            "در حال حاضر محصولی برای فروش وجود ندارد.",
            reply_markup=get_main_keyboard(),
        )
        return

    fixed = [item for item in products if not is_custom_plan(item)]
    if len(products) == 1 and len(fixed) == 1:
        await buy_product_for(message.from_user, message, fixed[0])
        return

    await message.answer(
        "🛒 محصول موردنظر را انتخاب کن:",
        reply_markup=products_keyboard(user_id=message.from_user.id),
    )


def custom_plan_rules_text(plan) -> str:
    """A plan's limits and rates in Persian digits, for admin-facing texts."""
    if not custom_plan_is_complete(plan):
        return "تنظیماتش کامل نیست (حداکثر حجم، حداکثر روز یا قیمت هر گیگ ثبت نشده) و به مشتری نمایش داده نمی‌شود."
    discount = float(plan["extra_30d_discount_percent"] or 0)
    text = (
        f"حجم از <b>{fa_number(plan['volume_gb'])}</b> تا <b>{fa_number(plan['max_volume_gb'])}</b> گیگ، "
        f"هر گیگ <b>{fa_number(plan['price_per_gb'])}</b> تومان؛ "
        f"مدت از ۱ تا <b>{fa_number(plan['max_days'])}</b> روز"
    )
    if discount:
        text += f"؛ بیش از ۳۰ روز، به ازای هر ۳۰ روزِ اضافه <b>{fa_number(discount)}٪</b> تخفیف"
    return text + "."


def _plan_summary(plan, volume, duration_days, quote: dict) -> str:
    """The lines under '🧩 کانفیگ دلخواه شما' on the payment screen."""
    lines = [
        f"📊 حجم: <b>{fa_number(volume)}</b> گیگ × {fa_number(plan['price_per_gb'])} = "
        f"<b>{fa_number(quote['volume_price'])}</b> تومان",
        f"⏳ مدت: <b>{fa_number(duration_days)}</b> روز",
    ]
    if quote["discount_amount"]:
        lines.append(
            f"🏷 تخفیف بیش از ۳۰ روز ({fa_number(quote['discount_percent'])}٪): "
            f"<b>−{fa_number(quote['discount_amount'])}</b> تومان"
        )
    return "\n".join(lines)


@dp.callback_query(F.data.startswith("custom_config:"))
async def custom_config_pick(callback: CallbackQuery, state: FSMContext):
    """'🧩 کانفیگ دلخواه' pressed: ask for the volume, in GB."""
    raw_id = callback.data.split(":", 1)[1]
    plan = get_product(int(raw_id)) if raw_id.isdigit() else None
    if plan is None or not is_custom_plan(plan) or not custom_plan_is_complete(plan):
        await callback.answer("این کانفیگ دلخواه در حال حاضر در دسترس نیست.", show_alert=True)
        return
    save_user(callback.from_user)
    await state.clear()
    await state.set_state(CustomConfigStates.waiting_volume)
    await state.update_data(custom_plan_id=plan["id"])
    await callback.message.answer(
        "🧩 <b>کانفیگ دلخواه</b>\n\n"
        f"قیمت: هر گیگ <b>{fa_number(plan['price_per_gb'])}</b> تومان\n"
        f"حجم می‌تواند بین <b>{fa_number(plan['volume_gb'])}</b> تا <b>{fa_number(plan['max_volume_gb'])}</b> گیگ باشد.\n\n"
        "📊 حجم موردنظر را برحسب گیگ بفرست.\n"
        "مثال: 20",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(CustomConfigStates.waiting_volume)
async def custom_config_volume(message: Message, state: FSMContext):
    """The customer's volume; must be a number inside the plan's range."""
    data = await state.get_data()
    plan = get_product(data.get("custom_plan_id") or 0)
    if plan is None or not custom_plan_is_complete(plan):
        await state.clear()
        await message.answer("این کانفیگ دیگر در دسترس نیست؛ دوباره از «🛒 خرید اشتراک» شروع کن.", reply_markup=get_main_keyboard())
        return
    volume = parse_number(message.text)
    if volume is None or volume <= 0:
        await message.answer("فقط عدد وارد کن؛ مثلاً 20", reply_markup=cancel_keyboard)
        return
    if volume < float(plan["volume_gb"]):
        await message.answer(
            f"حداقل حجم این کانفیگ {fa_number(plan['volume_gb'])} گیگ است. یک عدد برابر یا بیشتر بفرست:",
            reply_markup=cancel_keyboard,
        )
        return
    if volume > float(plan["max_volume_gb"]):
        await message.answer(
            f"حداکثر حجم این کانفیگ {fa_number(plan['max_volume_gb'])} گیگ است. یک عدد برابر یا کمتر بفرست:",
            reply_markup=cancel_keyboard,
        )
        return
    await state.update_data(custom_volume=volume)
    await state.set_state(CustomConfigStates.waiting_duration)
    discount = float(plan["extra_30d_discount_percent"] or 0)
    await message.answer(
        "⏳ مدت موردنظر را برحسب روز بفرست.\n"
        f"حداقل ۱ روز و حداکثر <b>{fa_number(plan['max_days'])}</b> روز."
        + (f"\nبیش از ۳۰ روز، به ازای هر ۳۰ روزِ اضافه <b>{fa_number(discount)}٪</b> تخفیف می‌گیری." if discount else ""),
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )


@dp.message(CustomConfigStates.waiting_duration)
async def custom_config_duration(message: Message, state: FSMContext):
    """The customer's duration; then the order is priced and the payment step opens."""
    data = await state.get_data()
    plan = get_product(data.get("custom_plan_id") or 0)
    volume = data.get("custom_volume")
    if plan is None or not custom_plan_is_complete(plan) or volume is None:
        await state.clear()
        await message.answer("این کانفیگ دیگر در دسترس نیست؛ دوباره از «🛒 خرید اشتراک» شروع کن.", reply_markup=get_main_keyboard())
        return
    duration_value = parse_number(message.text)
    if duration_value is None or duration_value <= 0 or duration_value != int(duration_value):
        await message.answer("فقط عدد وارد کن؛ مثلاً 90", reply_markup=cancel_keyboard)
        return
    duration = int(duration_value)
    if duration > int(plan["max_days"]):
        await message.answer(
            f"حداکثر مدت این کانفیگ {fa_number(plan['max_days'])} روز است. یک عدد برابر یا کمتر بفرست:",
            reply_markup=cancel_keyboard,
        )
        return
    try:
        quote = custom_plan_quote(plan, volume, duration)
    except ValueError:
        await state.clear()
        await message.answer("حجم یا مدت انتخاب‌شده در بازه‌ی این کانفیگ نیست؛ دوباره از «🛒 خرید اشتراک» شروع کن.", reply_markup=get_main_keyboard())
        return
    await state.clear()
    order, error = create_order(
        telegram_id=message.from_user.id,
        product_id=plan["id"],
        duration_days=duration,
        volume_gb=volume,
    )
    if error:
        await message.answer(error, reply_markup=get_main_keyboard())
        return
    await _render_order_payment_message(
        message.from_user,
        message,
        order,
        header="🧩 <b>کانفیگ دلخواه شما</b>",
        show_reseller_note=False,
    )


async def _render_order_payment_message(
    actor,
    message: Message,
    order,
    *,
    header: str = "🛍 <b>روش پرداخت را انتخاب کن</b>",
    show_reseller_note: bool = True,
):
    """Render the order payment summary + keyboard, accurately reflecting reseller and discount prices."""
    order_dict = dict(order)
    product = get_product(order_dict["product_id"])
    prod_dict = dict(product) if product else {}
    user = get_user(actor.id)
    balance = float(user["balance"]) if user else 0.0
    final_price = float(order_dict["amount"])
    has_discount = bool(order_dict.get("discount_code")) and float(order_dict.get("discount_amount") or 0) > 0
    affordable = balance >= final_price

    lines = [header, ""]
    if prod_dict.get("name"):
        if is_custom_plan(prod_dict):
            lines.append(f"📦 {html.escape(str(prod_dict['name']))}")
        else:
            lines.append(f"📦 محصول: <b>{html.escape(str(prod_dict['name']))}</b>")

    if is_custom_plan(prod_dict) and order_dict.get("volume_gb") and order_dict.get("duration_days"):
        shown_quote = custom_plan_quote(prod_dict, float(order_dict["volume_gb"]), int(order_dict["duration_days"]))
        lines.append(_plan_summary(prod_dict, float(order_dict["volume_gb"]), int(order_dict["duration_days"]), shown_quote))
    else:
        if prod_dict.get("duration_days") is not None:
            lines.append(f"⏳ مدت: <b>{prod_dict['duration_days']}</b> روز")
        if prod_dict.get("volume_gb") is not None:
            lines.append(f"📊 حجم: <b>{prod_dict['volume_gb']} GB</b>")

    if has_discount:
        orig_val = float(order_dict.get("original_amount") or final_price)
        disc_val = float(order_dict.get("discount_amount") or 0)
        code_str = html.escape(str(order_dict.get("discount_code") or ""))
        lines.append(f"💵 قیمت اصلی: <s>{fa_number(orig_val)}</s> تومان")
        lines.append(f"🏷 کد تخفیف (<code>{code_str}</code>): <b>−{fa_number(disc_val)}</b> تومان")
        lines.append(f"💰 مبلغ قابل پرداخت: <b>{fa_number(final_price)}</b> تومان")
    else:
        if show_reseller_note and prod_dict.get("price") is not None:
            discount_note = reseller_price_note(actor.id, float(prod_dict["price"]))
            if discount_note:
                lines.append(html.escape(discount_note))
        lines.append(f"💰 مبلغ قابل پرداخت: <b>{fa_number(final_price)}</b> تومان")

    lines.append(f"\n👛 موجودی کیف پول شما: <b>{fa_number(balance)}</b> تومان")

    await message.answer(
        "\n".join(lines),
        reply_markup=buy_payment_method_keyboard(order_dict["id"], wallet_ok=affordable, has_discount=has_discount),
        parse_mode="HTML",
    )


async def buy_product_for(actor, message: Message, product):
    """Open the payment step (shared by the product list and the single-product shortcut).

    `actor` is the Telegram user who is buying. It is passed explicitly: when
    this runs from a callback, `message` is the message the bot sent, so
    message.from_user is the bot and the order would be stored under the
    bot's id.
    """
    order, error = create_order(
        telegram_id=actor.id,
        product_id=product["id"],
    )

    if error:
        await message.answer(
            error,
            reply_markup=get_main_keyboard(),
        )
        return

    await _render_order_payment_message(
        actor,
        message,
        order,
        header="🛍 <b>روش پرداخت را انتخاب کن</b>",
        show_reseller_note=True,
    )


@dp.callback_query(F.data.startswith("buy:"))
async def buy_product_callback(
    callback: CallbackQuery,
):
    save_user(callback.from_user)

    product_id = int(
        callback.data.split(":")[1]
    )

    product = get_product(product_id)

    if product is None:
        await callback.answer(
            "محصول پیدا نشد.",
            show_alert=True,
        )
        return

    if product["category_id"] is None and get_stock(product_id) <= 0:
        await callback.answer(
            "موجودی این محصول تمام شده است.",
            show_alert=True,
        )
        return

    await buy_product_for(callback.from_user, callback.message, product)
    await callback.answer()


@dp.callback_query(F.data.startswith("pay_gateway:"))
async def _dispatch_pay_gateway(callback: CallbackQuery):
    await pay_gateway_callback(callback)


async def pay_gateway_callback(callback: CallbackQuery, bot=None):
    """User pressed a crypto/other gateway button.

    The provider table exists and the admin can enable providers, but a real
    charge needs live credentials; until one is configured this tells the
    user the gateway is not ready instead of dying silently.
    """
    try:
        _, provider_key, order_id = callback.data.split(":", 2)
    except ValueError:
        await callback.answer("دستور نامعتبر است.", show_alert=True)
        return
    provider = next((p for p in enabled_payment_providers() if p["key"] == provider_key), None)
    if provider is None:
        await callback.answer("این درگاه دیگر فعال نیست.", show_alert=True)
        return
    if not provider.get("config", {}).get("api_key"):
        await callback.answer("این درگاه هنوز پیکربندی نشده است؛ کارت‌به‌کارت را انتخاب کن.", show_alert=True)
        return
    await callback.answer("درگاه انتخاب شد؛ ادامه‌ی پرداخت به‌زودی فعال می‌شود.", show_alert=True)


@dp.callback_query(F.data.startswith("pay_card:"))
async def pay_card_callback(
    callback: CallbackQuery,
):
    order_id = int(
        callback.data.split(":")[1]
    )

    order = get_order(order_id)

    if order is None:
        await callback.answer(
            "سفارش پیدا نشد.",
            show_alert=True,
        )
        return

    if order["telegram_id"] != callback.from_user.id:
        await callback.answer(
            "این سفارش متعلق به شما نیست.",
            show_alert=True,
        )
        return

    if order["status"] != "pending_payment":
        await callback.answer(
            "این سفارش قبلاً پردازش شده است.",
            show_alert=True,
        )
        return

    disc_note = ""
    if order["discount_code"] and float(order["discount_amount"] or 0) > 0:
        disc_note = (
            f"🏷 کد تخفیف (<code>{html.escape(str(order['discount_code']))}</code>): "
            f"<b>−{float(order['discount_amount']):,.0f}</b> تومان\n"
        )

    await callback.message.answer(
        "💳 <b>پرداخت کارت‌به‌کارت</b>\n\n"
        f"📦 محصول: "
        f"<b>{html.escape(order['product_name'])}</b>\n"
        f"⏳ مدت: "
        f"<b>{order['duration_days']}</b> روز\n"
        f"📊 حجم: "
        f"<b>{order['volume_gb']} GB</b>\n"
        f"{disc_note}"
        f"💰 مبلغ قابل پرداخت: "
        f"<b>{order['amount']:,.0f}</b> تومان\n\n"
        "لطفاً مبلغ دقیق را به شماره کارت زیر "
        "کارت‌به‌کارت کن:\n\n"
        f"💳 شماره کارت:\n"
        f"<code>{html.escape(card_details()[0])}</code>\n\n"
        f"👤 به نام: "
        f"<b>{html.escape(card_details()[1])}</b>\n\n"
        "بعد از انجام کارت‌به‌کارت، روی دکمه "
        "«ارسال رسید پرداخت» بزن و عکس رسید را ارسال کن.\n\n"
        + review_timer_text("سفارش"),
        reply_markup=payment_keyboard(
            order["id"]
        ),
        parse_mode="HTML",
    )

    await callback.answer()


@dp.callback_query(F.data.startswith("apply_discount:"))
async def apply_discount_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer("سفارش نامعتبر است.", show_alert=True)
        return

    order = get_order(order_id)
    if order is None or order["telegram_id"] != callback.from_user.id:
        await callback.answer("سفارش پیدا نشد.", show_alert=True)
        return
    if order["status"] != "pending_payment":
        await callback.answer("برای این سفارش دیگر امکان اعمال کد تخفیف وجود ندارد.", show_alert=True)
        return

    await state.set_state(UserStates.waiting_discount_code)
    await state.update_data(discount_order_id=order_id)
    cancel_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=tr("discount_btn_cancel"), callback_data=f"cancel_discount:{order_id}")]
        ]
    )
    await callback.message.answer(
        tr("discount_prompt"),
        reply_markup=cancel_kb,
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("cancel_discount:"))
async def cancel_discount_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    await state.clear()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.answer("انصراف از وارد کردن کد تخفیف.")


@dp.callback_query(F.data.startswith("remove_discount:"))
async def remove_discount_callback(
    callback: CallbackQuery,
):
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer("سفارش نامعتبر است.", show_alert=True)
        return

    order = get_order(order_id)
    if order is None or order["telegram_id"] != callback.from_user.id:
        await callback.answer("سفارش پیدا نشد.", show_alert=True)
        return
    if order["status"] != "pending_payment":
        await callback.answer("امکان حذف کد تخفیف برای این سفارش وجود ندارد.", show_alert=True)
        return

    ok, _ = discounts_mod.remove_discount_from_order(
        get_db,
        order_id=order_id,
        telegram_id=callback.from_user.id,
    )
    if not ok:
        await callback.answer("امکان حذف کد تخفیف نبود.", show_alert=True)
        return

    updated_order = get_order(order_id)
    await callback.answer(tr("discount_removed"), show_alert=False)
    if updated_order:
        await _render_order_payment_message(callback.from_user, callback.message, updated_order)


@dp.message(UserStates.waiting_discount_code)
async def receive_discount_code(
    message: Message,
    state: FSMContext,
):
    if message.text and message.text.strip() in ("❌ لغو", "انصراف", "/cancel"):
        await state.clear()
        await message.answer("ورود کد تخفیف لغو شد.", reply_markup=get_main_keyboard())
        return

    # Mandatory membership enforcement right at discount entry too
    if not is_admin(message.from_user.id):
        check = await check_user_required_channels(message.from_user.id)
        if not check.passed:
            await state.clear()
            await message.answer(
                _membership_prompt_text(),
                reply_markup=join_channel_keyboard(check.missing_channels, next_action="buy"),
                parse_mode="HTML",
            )
            return

    data = await state.get_data()
    order_id = data.get("discount_order_id")
    if not order_id:
        await state.clear()
        await message.answer("سفارش فعالی برای اعمال کد تخفیف پیدا نشد.", reply_markup=get_main_keyboard())
        return

    order = get_order(int(order_id))
    if order is None or order["telegram_id"] != message.from_user.id or order["status"] != "pending_payment":
        await state.clear()
        await message.answer("این سفارش دیگر در انتظار پرداخت نیست.", reply_markup=get_main_keyboard())
        return

    # Compute true pre-discount base amount (in case another code is currently applied on this order)
    orig_amount = float(order["original_amount"]) if order["original_amount"] is not None else float(order["amount"])

    res = discounts_mod.reserve_discount_for_order(
        get_db,
        order_id=int(order_id),
        telegram_id=message.from_user.id,
        product_id=int(order["product_id"]),
        code=message.text or "",
        original_amount=orig_amount,
    )
    if not res.valid:
        await message.answer(
            res.error_message or tr("discount_err_not_found"),
            reply_markup=cancel_keyboard,
        )
        return

    await state.clear()
    updated_order = get_order(int(order_id))
    applied_code = str(res.code_row["code"]) if res.code_row else discounts_mod.normalize_code(message.text)
    if updated_order:
        await _render_order_payment_message(
            message.from_user,
            message,
            updated_order,
            header=tr(
                "discount_applied",
                code=html.escape(applied_code),
                original=fa_number(res.original_amount),
                discount=fa_number(res.discount_amount),
                final=fa_number(res.final_amount),
            ),
            show_reseller_note=False,
        )


@dp.callback_query(F.data.startswith("pay_wallet:"))
async def pay_wallet_callback(
    callback: CallbackQuery,
):
    order_id = int(
        callback.data.split(":")[1]
    )

    order = get_order(order_id)

    if order is None:
        await callback.answer(
            "سفارش پیدا نشد.",
            show_alert=True,
        )
        return

    if order["telegram_id"] != callback.from_user.id:
        await callback.answer(
            "این سفارش متعلق به شما نیست.",
            show_alert=True,
        )
        return

    if order["status"] != "pending_payment":
        await callback.answer(
            "این سفارش قبلاً پردازش شده است.",
            show_alert=True,
        )
        return

    if order["category_id"] is not None:
        try:
            result = await pay_xui_order_with_wallet(order_id)
        except XUIError as error:
            await callback.answer(str(error), show_alert=True)
            return
        except Exception as error:
            print("خطا در پرداخت پنلی:", error)
            await callback.answer("ساخت اشتراک در پنل ناموفق بود؛ مبلغ برگشت داده شد.", show_alert=True)
            return
        if not result or not result.get("success"):
            await callback.answer((result or {}).get("message", "پرداخت انجام نشد."), show_alert=True)
            return
        delivered = await deliver_product_safely(result)
        await callback.answer("✅ اشتراک ساخته و تحویل شد." if delivered else "✅ اشتراک ساخته شد؛ لینک را از «📦 اشتراک‌های من» بگیر.", show_alert=not delivered)
        return

    try:
        result = pay_order_with_wallet(
            order_id=order_id,
        )
    except Exception as error:
        print("خطا در پرداخت با کیف پول:", error)
        await callback.answer("خطایی رخ داد. دوباره تلاش کن.", show_alert=True)
        return

    if not result["success"]:
        await callback.answer(
            result["message"],
            show_alert=True,
        )
        return

    try:
        await callback.message.edit_reply_markup(
            reply_markup=None
        )
    except Exception:
        pass

    await send_product_to_user(result)

    await callback.answer(
        "✅ پرداخت با موفقیت از کیف پول انجام شد."
    )


@dp.message(F.text == "🎁 تست رایگان")
async def free_trial_handler(
    message: Message,
    state: FSMContext = None,
    actor=None,
):
    user = actor or message.from_user
    user_id = user.id
    save_user(user)

    if has_claimed_trial(user_id):
        await message.answer(
            "⛔ شما قبلاً از تست رایگان استفاده کرده‌اید.\n"
            "هر کاربر فقط یک‌بار می‌تواند تست رایگان دریافت کند.",
            reply_markup=get_main_keyboard(),
        )
        return

    trial_settings = get_trial_settings()
    panel_trial_failed = False
    if trial_settings and trial_settings["category_id"] and trial_settings["active"]:
        category = get_category_with_panel(trial_settings["category_id"])
        if category:
            # Reserve the single trial first: the INSERT is atomic, so racing
            # taps cannot both provision. Provisioning and delivery undo the
            # reservation if they fail, so a broken delivery never burns it.
            if not save_trial_claim(user_id, "reserving"):
                await message.answer(
                    "⛔ شما قبلاً از تست رایگان استفاده کرده‌اید.",
                    reply_markup=get_main_keyboard(),
                )
                return
            email = f"trial_{user_id}_{secrets.token_hex(3)}"
            try:
                result = await provision_xui_subscription(
                    dict(category),
                    email=email,
                    days=int(trial_settings["duration_days"] or 1),
                    volume_gb=float(trial_settings["volume_gb"] or 1),
                    telegram_id=user_id,
                )
                links = result["links"]
                if not links:
                    raise XUIError("پنل لینکی برنگرداند.")
                await send_subscription_to_user(
                    user_id,
                    title="🎁 تست رایگان شما فعال شد!",
                    links=links,
                    product_name="تست رایگان",
                    duration_days=int(trial_settings["duration_days"] or 1),
                    volume_gb=float(trial_settings["volume_gb"] or 1),
                )
                connection = get_db()
                try:
                    connection.execute("UPDATE trial_claims SET config = ? WHERE telegram_id = ?", ("\n".join(links), user_id))
                    connection.commit()
                finally:
                    connection.close()
                return
            except Exception as error:
                # The panel client may already exist at this point (the failure can
                # be in reading it back or delivering the link). Remember it: the
                # fallback below must not create a second subscription, and the
                # reservation is only released when nothing was provisioned.
                print("خطا در ساخت تست پنلی:", error, flush=True)
                result = locals().get("result")
                # Undo everything so the user can simply try again: the claim
                # is released and the just-created panel user is removed. A
                # broken delivery must never burn the one trial a user gets,
                # and the manual-stock fallback must not double-provision.
                release_trial_claim(user_id)
                panel_trial_failed = True
                try:
                    await remove_orphan_client(panel_client(dict(category)), email)
                except Exception as cleanup_error:
                    print("خطا در پاک‌سازی کاربر تست:", cleanup_error, flush=True)

    if panel_trial_failed:
        await message.answer(
            "😔 ساخت تست رایگان در این لحظه ممکن نشد. چند لحظه بعد دوباره امتحان کن.",
            reply_markup=get_main_keyboard(),
        )
        return

    if get_trial_stock() <= 0:
        await message.answer(
            "😔 در حال حاضر موجودی تست رایگان تمام شده است.\n"
            "بعداً دوباره تلاش کن.",
            reply_markup=get_main_keyboard(),
        )
        return

    try:
        result = await claim_trial(user_id)

    except Exception as error:
        print(
            "خطا هنگام واگذاری تست رایگان:",
            error,
        )

        await message.answer(
            "خطایی رخ داد. دوباره تلاش کن.",
            reply_markup=get_main_keyboard(),
        )
        return

    if not result["success"]:
        await message.answer(
            f"⛔ {result['message']}",
            reply_markup=get_main_keyboard(),
        )
        return

    safe_config = html.escape(result["config"])

    await message.answer(
        "🎁 <b>تست رایگان شما فعال شد!</b>\n\n"
        "🔐 <b>کانفیگ تست شما:</b>\n"
        f"<code>{safe_config}</code>\n\n"
        "کانفیگ را کپی کن و داخل برنامه اتصال وارد کن.",
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "close_message")
async def close_message_callback(
    callback: CallbackQuery,
):
    try:
        await callback.message.delete()
    except Exception:
        pass

    await callback.answer()


# =========================================================
# دکمه ارسال رسید
# =========================================================

@dp.callback_query(F.data.startswith("send_receipt:"))
async def send_receipt_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    order_id = int(
        callback.data.split(":")[1]
    )

    order = get_order(order_id)

    if order is None:
        await callback.answer(
            "سفارش پیدا نشد.",
            show_alert=True,
        )
        return

    if order["telegram_id"] != callback.from_user.id:
        await callback.answer(
            "این سفارش متعلق به شما نیست.",
            show_alert=True,
        )
        return

    if order["status"] != "pending_payment":
        await callback.answer(
            "این سفارش قبلاً رسید گرفته یا بررسی شده است.",
            show_alert=True,
        )
        return

    await state.set_state(
        UserStates.waiting_payment_proof
    )

    await state.update_data(
        payment_order_id=order_id
    )

    await callback.message.answer(
        "📤 <b>حالا رسید پرداخت را ارسال کن.</b>\n\n"
        "می‌توانی عکس رسید کارت‌به‌کارت را بفرستی.\n"
        "اگر عکس نداری، متن رسید شامل مبلغ، "
        "زمان واریز و چهار رقم آخر کارت را ارسال کن.\n"
        "برای انصراف، «❌ لغو» را بفرست.",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )

    await callback.answer()


# =========================================================
# لغو سفارش
# =========================================================

@dp.callback_query(F.data.startswith("cancel_order:"))
async def cancel_order_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    order_id = int(
        callback.data.split(":")[1]
    )

    order = get_order(order_id)

    if order is None:
        await callback.answer(
            "سفارش پیدا نشد.",
            show_alert=True,
        )
        return

    if order["telegram_id"] != callback.from_user.id:
        await callback.answer(
            "این سفارش متعلق به شما نیست.",
            show_alert=True,
        )
        return

    cancelled = cancel_order(
        order_id=order_id,
        telegram_id=callback.from_user.id,
    )

    if not cancelled:
        await callback.answer(
            "این سفارش قابل لغو نیست.",
            show_alert=True,
        )
        return

    await state.clear()

    await callback.message.answer(
        "❌ سفارش لغو شد.",
        reply_markup=get_main_keyboard(),
    )

    await callback.answer(
        "سفارش لغو شد."
    )


# =========================================================
# دریافت عکس رسید
# =========================================================

@dp.message(
    UserStates.waiting_payment_proof,
    F.photo,
)
async def receive_photo_receipt(
    message: Message,
    state: FSMContext,
):
    data = await state.get_data()

    order_id = data.get(
        "payment_order_id"
    )

    if not order_id:
        await state.clear()

        await message.answer(
            "سفارش فعالی برای ارسال رسید وجود ندارد.",
            reply_markup=get_main_keyboard(),
        )
        return

    order = get_order(order_id)

    if order is None:
        await state.clear()

        await message.answer(
            "سفارش پیدا نشد.",
            reply_markup=get_main_keyboard(),
        )
        return

    if order["telegram_id"] != message.from_user.id:
        await message.answer(
            "این سفارش متعلق به شما نیست."
        )
        return

    if order["status"] != "pending_payment":
        await state.clear()

        await message.answer(
            "این سفارش قبلاً رسید گرفته یا بررسی شده است.",
            reply_markup=get_main_keyboard(),
        )
        return

    file_id = message.photo[-1].file_id
    caption = message.caption or ""

    updated = update_order_proof(
        order_id=order_id,
        proof_type="photo",
        proof_file_id=file_id,
        proof_text=caption,
    )

    if not updated:
        await state.clear()

        await message.answer(
            "رسید این سفارش قبلاً ثبت شده است.",
            reply_markup=get_main_keyboard(),
        )
        return

    await state.clear()

    await message.answer(
        "✅ رسید پرداخت با موفقیت دریافت شد.\n\n"
        "رسید برای ادمین ارسال شد. بعد از تأیید ادمین، "
        "اشتراک برایت ارسال می‌شود.",
        reply_markup=get_main_keyboard(),
    )

    await send_order_to_admins(order_id)


# =========================================================
# دریافت متن رسید
# =========================================================

@dp.message(
    UserStates.waiting_payment_proof,
    F.text,
)
async def receive_text_receipt(
    message: Message,
    state: FSMContext,
):
    if message.text == "❌ لغو":
        await state.clear()

        await message.answer(
            "ارسال رسید لغو شد.",
            reply_markup=get_main_keyboard(),
        )
        return

    data = await state.get_data()

    order_id = data.get(
        "payment_order_id"
    )

    if not order_id:
        await state.clear()

        await message.answer(
            "سفارش فعالی برای ارسال رسید وجود ندارد.",
            reply_markup=get_main_keyboard(),
        )
        return

    order = get_order(order_id)

    if order is None:
        await state.clear()

        await message.answer(
            "سفارش پیدا نشد.",
            reply_markup=get_main_keyboard(),
        )
        return

    if order["telegram_id"] != message.from_user.id:
        await message.answer(
            "این سفارش متعلق به شما نیست."
        )
        return

    if order["status"] != "pending_payment":
        await state.clear()

        await message.answer(
            "این سفارش قبلاً رسید گرفته یا بررسی شده است.",
            reply_markup=get_main_keyboard(),
        )
        return

    proof_text = message.text.strip()

    if len(proof_text) < 3:
        await message.answer(
            "متن رسید معتبر نیست. جزئیات واریز را ارسال کن."
        )
        return

    updated = update_order_proof(
        order_id=order_id,
        proof_type="text",
        proof_text=proof_text,
    )

    if not updated:
        await state.clear()

        await message.answer(
            "رسید این سفارش قبلاً ثبت شده است.",
            reply_markup=get_main_keyboard(),
        )
        return

    await state.clear()

    await message.answer(
        "✅ متن رسید دریافت شد.\n\n"
        "رسید برای ادمین ارسال شد. لطفا تا تایید رسید منتظر بمانید."
        " .بعد از تایید اشتراک خودکار برای شما ارسال میشود",
        reply_markup=get_main_keyboard(),
    )

    await send_order_to_admins(order_id)


# =========================================================
# تأیید سفارش توسط ادمین
# =========================================================

@dp.callback_query(F.data.startswith("approve_order:"))
async def approve_order_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "شما ادمین نیستید.",
            show_alert=True,
        )
        return

    order_id = int(callback.data.split(":")[1])

    connection = get_db()
    order = connection.execute(
        """
        SELECT orders.*, products.name AS product_name, products.category_id,
               products.price, products.duration_days, products.volume_gb,
               xui_panels.base_url, xui_panels.api_token, xui_panels.panel_type,
               xui_panels.subscription_url, categories.inbound_ids
        FROM orders JOIN products ON products.id = orders.product_id
        LEFT JOIN categories ON categories.id = products.category_id
        LEFT JOIN xui_panels ON xui_panels.id = categories.panel_id
        WHERE orders.id = ?
        """,
        (order_id,),
    ).fetchone()
    connection.close()
    if order is None:
        await callback.answer("سفارش پیدا نشد.", show_alert=True)
        return

    if order["category_id"] is not None:
        try:
            result = await approve_xui_order(
                order_id=order_id,
                approved_by=callback.from_user.id,
            )
        except XUIError as error:
            await callback.answer(str(error), show_alert=True)
            return
        except Exception as error:
            print("خطا هنگام ساخت اشتراک در پنل:", error)
            await callback.answer("ساخت اشتراک در پنل ناموفق بود؛ سفارش برای تلاش دوباره باقی ماند.", show_alert=True)
            return
        if not result or not result.get("success"):
            await callback.answer((result or {}).get("message", "تأیید انجام نشد."), show_alert=True)
            return
    else:
        try:
            result = approve_order(
                order_id=order_id,
                approved_by=callback.from_user.id,
            )
        except Exception as error:
            print(
                "خطا هنگام تأیید سفارش:",
                error,
            )

            await callback.answer(
                "خطا هنگام تأیید سفارش.",
                show_alert=True,
            )
            return

    if not result["success"]:
        await callback.answer(
            result["message"],
            show_alert=True,
        )
        return

    try:
        await send_product_to_user(result)

    except Exception as error:
        print(
            "خطا در ارسال کانفیگ برای کاربر:",
            error,
        )

    try:
        await callback.message.edit_reply_markup(
            reply_markup=None
        )
    except Exception:
        pass

    await callback.message.answer(
        f"✅ سفارش شماره "
        f"<code>{order_id}</code> تأیید شد.\n"
        "کانفیگ برای کاربر ارسال شد.",
        parse_mode="HTML",
    )

    await callback.answer(
        "پرداخت تأیید شد."
    )


# =========================================================
# رد سفارش توسط ادمین
# =========================================================

@dp.callback_query(F.data.startswith("reject_order:"))
async def reject_order_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "شما ادمین نیستید.",
            show_alert=True,
        )
        return

    order_id = int(
        callback.data.split(":")[1]
    )

    rejected = reject_order(
        order_id=order_id,
        admin_id=callback.from_user.id,
    )

    if not rejected:
        await callback.answer(
            "این سفارش قبلاً بررسی شده است.",
            show_alert=True,
        )
        return

    order = get_order(order_id)

    if order:
        try:
            await bot.send_message(
                order["telegram_id"],
                "❌ رسید پرداخت شما رد شد.\n\n"
                "اگر فکر می‌کنی اشتباهی رخ داده، "
                "با پشتیبانی تماس بگیر.",
                reply_markup=get_main_keyboard(),
            )
        except Exception as error:
            print(
                "خطا در ارسال پیام رد سفارش:",
                error,
            )

    try:
        await callback.message.edit_reply_markup(
            reply_markup=None
        )
    except Exception:
        pass

    await callback.message.answer(
        f"❌ سفارش شماره "
        f"<code>{order_id}</code> رد شد.",
        parse_mode="HTML",
    )

    await callback.answer(
        "سفارش رد شد."
    )


# =========================================================
# تعرفه‌ها
# =========================================================

@dp.message(F.text == "📦 اشتراک‌های من")
async def my_subscriptions_handler(
    message: Message,
    actor=None,
):
    user = actor or message.from_user
    user_id = user.id
    save_user(user)

    orders = get_user_approved_orders(
        user_id
    )

    trial_claim = get_user_trial_claim(
        user_id
    )

    if not orders and not trial_claim:
        await message.answer(
            "📦 هنوز هیچ اشتراک فعالی نداری.\n\n"
            "برای خرید، از دکمه «🛒 خرید اشتراک» استفاده کن.",
            reply_markup=get_main_keyboard(),
        )
        return

    text = "📦 <b>اشتراک‌های من</b>\n\n"

    if trial_claim:
        trial_subscription = trial_claim["config"] or "—"
        text += (
            "🎁 <b>تست رایگان</b>\n"
            f"📅 تاریخ دریافت: {trial_claim['claimed_at']}\n"
            f"🔗 Subscription:\n<code>{html.escape(trial_subscription)}</code>\n\n"
        )

    for order in orders:
        subscription = order["subscription_url"] or order["delivered_config"] or "—"
        text += (
            f"🛍 <b>{html.escape(order['product_name'])}</b>\n"
            f"⏳ مدت: {order['duration_days']} روز\n"
            f"📊 حجم: {order['volume_gb']} GB\n"
            f"📅 تاریخ فعال‌سازی: {order['approved_at']}\n"
            f"🔗 Subscription:\n<code>{html.escape(subscription)}</code>\n\n"
        )

    await message.answer(
        text,
        reply_markup=subscriptions_keyboard(orders),
        parse_mode="HTML",
    )


def _load_order_usage_row(order_id: int, telegram_id: int):
    connection = get_db()
    try:
        return connection.execute(
            """
            SELECT orders.*, products.name AS product_name, products.category_id,
                   xui_panels.base_url, xui_panels.api_token, xui_panels.panel_type,
                   xui_panels.subscription_url, xui_panels.name AS panel_name
            FROM orders JOIN products ON products.id = orders.product_id
            LEFT JOIN categories ON categories.id = products.category_id
            LEFT JOIN xui_panels ON xui_panels.id = categories.panel_id
            WHERE orders.id = ? AND orders.telegram_id = ? AND orders.status = 'approved'
            """,
            (order_id, telegram_id),
        ).fetchone()
    finally:
        connection.close()


def _build_usage_card_data(order, traffic: dict) -> usage_card_mod.UsageCardData:
    traffic = traffic or {}
    up = float(traffic.get("up") or 0)
    down = float(traffic.get("down") or 0)
    total = float(traffic.get("total") or 0)
    expiry_ms = int(traffic.get("expiryTime") or 0)
    enable = traffic.get("enable", True)
    status = "active" if enable else "disabled"
    username = (
        str(traffic.get("username") or "").strip()
        or str(order["xui_email"] or "").strip()
        or str(order["telegram_id"])
    )
    return usage_card_mod.UsageCardData(
        config_id=order["id"],
        username=username,
        used_bytes=up + down,
        total_bytes=total,
        expiry_ms=expiry_ms,
        status=status,
        service_name=str(order["product_name"] or ""),
    )


def _usage_card_keyboard(order_id: int, sub_url: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    clean_url = (sub_url or "").strip()
    if clean_url:
        if len(clean_url) <= usage_card_mod.TELEGRAM_COPY_TEXT_LIMIT:
            copy_btn = InlineKeyboardButton(
                text=tr("card_btn_copy"),
                copy_text=CopyTextButton(text=clean_url),
            )
        else:
            copy_btn = InlineKeyboardButton(
                text=tr("card_btn_copy"),
                callback_data=f"sub_copy:{order_id}",
            )
        rows.append([
            copy_btn,
            InlineKeyboardButton(text=tr("card_btn_qr"), callback_data=f"sub_qr:{order_id}"),
        ])
    rows.append([
        InlineKeyboardButton(text=tr("card_btn_refresh"), callback_data=f"sub_refresh:{order_id}"),
        InlineKeyboardButton(text=tr("card_btn_renew"), callback_data=f"sub_renew:{order_id}"),
    ])
    rows.append([
        InlineKeyboardButton(text=tr("card_btn_back"), callback_data="sub_back"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _usage_card_caption(order, traffic: dict, sub_url: str, settings: usage_card_mod.CardSettings) -> str:
    up = float((traffic or {}).get("up") or 0)
    down = float((traffic or {}).get("down") or 0)
    total = float((traffic or {}).get("total") or 0)
    used = up + down
    remaining = max(0.0, total - used) if total > 0 else 0.0
    expiry_ms = int((traffic or {}).get("expiryTime") or 0)
    days_label, date_label, _ = usage_card_mod.format_expiry_info(
        expiry_ms,
        calendar=settings.calendar,
        digits=settings.digits,
        tz_name=settings.tz_name,
    )
    svc_escaped = html.escape(str(order["product_name"] or ""))
    vpn_clean = (settings.brand_name or "").strip()
    if vpn_clean and vpn_clean != svc_escaped:
        lines = [tr("card_caption_header_vpn", service=svc_escaped, vpn=html.escape(vpn_clean))]
    else:
        lines = [tr("card_caption_header", service=svc_escaped)]
    if sub_url:
        lines.append(tr("card_caption_sub", url=html.escape(sub_url)))
    else:
        lines.append(tr("card_caption_no_url"))
    if total > 0:
        lines.append(
            tr(
                "card_caption_traffic",
                used=usage_card_mod.format_volume_compact(used, settings.digits),
                total=usage_card_mod.format_volume_compact(total, settings.digits),
                remaining=usage_card_mod.format_volume_compact(remaining, settings.digits),
            )
        )
    if date_label:
        lines.append(tr("card_caption_expiry", days=days_label, date=date_label))
    else:
        lines.append(tr("card_caption_expiry_unlimited"))
    return "\n".join(lines)


async def _load_card_settings_for_order(
    order,
    *,
    client=None,
    sub_url: str = "",
    use_cache: bool = True,
) -> tuple[usage_card_mod.CardSettings, str]:
    card_settings, settings_ver = usage_card_mod.load_card_settings_from_db(get_bot_setting)
    if not card_settings.brand_is_explicit:
        try:
            detected_vpn, _ = await resolve_card_vpn_name(
                order,
                client=client,
                sub_url=sub_url,
                probe_sub=bool(sub_url),
                use_cache=use_cache,
            )
            card_settings.brand_name = detected_vpn
        except Exception as error:
            logger.warning("VPN name detection failed for order %s: %s", order["id"], error)
            panel_fallback = _clean_vpn_name(order["panel_name"]) if order else None
            card_settings.brand_name = panel_fallback or ""
    return card_settings, settings_ver


@dp.callback_query(F.data.startswith("subscription_traffic:"))
async def subscription_traffic_callback(callback: CallbackQuery):
    try:
        order_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("شناسه اشتراک معتبر نیست.", show_alert=True)
        return
    order = _load_order_usage_row(order_id, callback.from_user.id)
    if order is None:
        await callback.answer(tr("card_not_found"), show_alert=True)
        return
    if not order["xui_email"] or not order["category_id"] or not order["base_url"]:
        await callback.answer("برای این اشتراک اطلاعات مصرف پنل در دسترس نیست.", show_alert=True)
        return
    client = panel_client(order)
    try:
        traffic = await client.get_traffic(order["xui_email"])
    except XUIError as error:
        await callback.answer(str(error), show_alert=True)
        return
    except Exception as error:
        logger.exception("Failed fetching traffic for order %s: %s", order_id, error)
        await callback.answer("دریافت اطلاعات مصرف از پنل با خطا مواجه شد.", show_alert=True)
        return

    sub_url = str(order["subscription_url"] or order["delivered_config"] or "").strip()
    card_settings, settings_ver = await _load_card_settings_for_order(order, client=client, sub_url=sub_url)
    markup = _usage_card_keyboard(order_id, sub_url)

    if not card_settings.enabled:
        fallback = (
            f"📊 <b>وضعیت اشتراک {html.escape(order['product_name'])}</b>\n\n"
            f"{format_traffic_status(traffic)}"
        )
        if sub_url:
            fallback += f"\n\n🔗 <b>لینک اشتراک:</b>\n<code>{html.escape(sub_url)}</code>"
        await callback.message.answer(fallback, reply_markup=markup, parse_mode="HTML")
        await callback.answer()
        return

    try:
        card_data = _build_usage_card_data(order, traffic)
        img_bytes, fmt, _ = await usage_card_mod.render_usage_card_async(
            card_data,
            settings=card_settings,
            settings_version=settings_ver,
        )
        caption = _usage_card_caption(order, traffic, sub_url, card_settings)
        await callback.message.answer_photo(
            BufferedInputFile(img_bytes, filename=usage_card_mod.card_filename(order_id, fmt)),
            caption=caption,
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception as error:
        logger.error(tr("card_render_fallback_log", order_id=order_id, error=error))
        fallback = (
            f"📊 <b>وضعیت اشتراک {html.escape(order['product_name'])}</b>\n\n"
            f"{format_traffic_status(traffic)}"
        )
        if sub_url:
            fallback += f"\n\n🔗 <b>لینک اشتراک:</b>\n<code>{html.escape(sub_url)}</code>"
        await callback.message.answer(fallback, reply_markup=markup, parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data.startswith("sub_refresh:"))
async def subscription_refresh_callback(callback: CallbackQuery):
    try:
        order_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("شناسه اشتراک معتبر نیست.", show_alert=True)
        return
    order = _load_order_usage_row(order_id, callback.from_user.id)
    if order is None:
        await callback.answer(tr("card_not_found"), show_alert=True)
        return
    if not order["xui_email"] or not order["category_id"] or not order["base_url"]:
        await callback.answer("برای این اشتراک اطلاعات مصرف پنل در دسترس نیست.", show_alert=True)
        return
    client = panel_client(order)
    try:
        traffic = await client.get_traffic(order["xui_email"])
    except XUIError as error:
        await callback.answer(str(error), show_alert=True)
        return
    except Exception as error:
        logger.exception("Failed refreshing traffic for order %s: %s", order_id, error)
        await callback.answer("بروزرسانی مصرف با خطا مواجه شد.", show_alert=True)
        return

    sub_url = str(order["subscription_url"] or order["delivered_config"] or "").strip()
    card_settings, settings_ver = await _load_card_settings_for_order(
        order, client=client, sub_url=sub_url, use_cache=False
    )
    markup = _usage_card_keyboard(order_id, sub_url)
    caption = _usage_card_caption(order, traffic, sub_url, card_settings)

    if card_settings.enabled and callback.message and callback.message.photo:
        try:
            card_data = _build_usage_card_data(order, traffic)
            img_bytes, fmt, _ = await usage_card_mod.render_usage_card_async(
                card_data,
                settings=card_settings,
                settings_version=settings_ver,
                force_refresh=True,
            )
            media = InputMediaPhoto(
                media=BufferedInputFile(img_bytes, filename=usage_card_mod.card_filename(order_id, fmt)),
                caption=caption,
                parse_mode="HTML",
            )
            await callback.message.edit_media(media=media, reply_markup=markup)
            await callback.answer("🔄 بروزرسانی شد.")
            return
        except Exception as error:
            err_txt = str(error).lower()
            if "message is not modified" in err_txt:
                await callback.answer(tr("card_refresh_unchanged"))
                return
            logger.warning("edit_message_media failed for order %s: %s", order_id, error)

    # Fallback when message wasn't a photo or card is disabled
    fallback = (
        f"📊 <b>وضعیت اشتراک {html.escape(order['product_name'])}</b>\n\n"
        f"{format_traffic_status(traffic)}"
    )
    if sub_url:
        fallback += f"\n\n🔗 <b>لینک اشتراک:</b>\n<code>{html.escape(sub_url)}</code>"
    await callback.message.answer(fallback, reply_markup=markup, parse_mode="HTML")
    await callback.answer("🔄 بروزرسانی شد.")


@dp.callback_query(F.data.startswith("sub_qr:"))
async def subscription_qr_callback(callback: CallbackQuery):
    try:
        order_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("شناسه اشتراک معتبر نیست.", show_alert=True)
        return
    order = _load_order_usage_row(order_id, callback.from_user.id)
    if order is None:
        await callback.answer(tr("card_not_found"), show_alert=True)
        return
    sub_url = str(order["subscription_url"] or order["delivered_config"] or "").strip()
    if not sub_url:
        await callback.answer("لینک اشتراکی برای ساخت QR ثبت نشده است.", show_alert=True)
        return
    qr_bytes = await usage_card_mod.generate_qr_png_async(sub_url)
    await callback.message.answer_photo(
        BufferedInputFile(qr_bytes, filename=f"sub_{order_id}_qr.png"),
        caption=tr("card_qr_caption", service=html.escape(str(order["product_name"] or ""))),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("sub_copy:"))
async def subscription_copy_callback(callback: CallbackQuery):
    try:
        order_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("شناسه اشتراک معتبر نیست.", show_alert=True)
        return
    order = _load_order_usage_row(order_id, callback.from_user.id)
    if order is None:
        await callback.answer(tr("card_not_found"), show_alert=True)
        return
    sub_url = str(order["subscription_url"] or order["delivered_config"] or "").strip()
    if not sub_url:
        await callback.answer("لینک اشتراک ثبت نشده است.", show_alert=True)
        return
    await callback.message.answer(
        f"🔗 <b>لینک اشتراک (برای کپی روی آن بزنید):</b>\n<code>{html.escape(sub_url)}</code>",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("sub_renew:"))
async def subscription_renew_callback(callback: CallbackQuery):
    await buy_start(callback.message, actor=callback.from_user)
    await callback.answer()


@dp.callback_query(F.data == "sub_back")
async def subscription_back_callback(callback: CallbackQuery):
    try:
        await callback.message.delete()
    except Exception:
        pass
    await my_subscriptions_handler(callback.message, actor=callback.from_user)
    await callback.answer()


# =========================================================
# آموزش و پشتیبانی
# =========================================================

@dp.message(F.text == "📚 آموزش اتصال")
async def tutorial_handler(
    message: Message,
    actor=None,
):
    await message.answer(
        "📚 <b>آموزش اتصال</b>\n\n"
        "سیستم‌عامل دستگاه خودت را انتخاب کن:",
        reply_markup=tutorial_os_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("tut_os:"))
async def tutorial_os_callback(
    callback: CallbackQuery,
):
    os_key = callback.data.split(":")[1]

    os_data = TUTORIAL_STRUCTURE.get(os_key)

    if os_data is None:
        await callback.answer(
            "سیستم‌عامل پیدا نشد.",
            show_alert=True,
        )
        return

    try:
        await callback.message.edit_text(
            f"📚 <b>آموزش اتصال - {os_data['label']}</b>\n\n"
            "کلاینت (برنامه اتصال) خودت را انتخاب کن:",
            reply_markup=tutorial_client_keyboard(os_key),
            parse_mode="HTML",
        )
    except Exception:
        pass

    await callback.answer()


@dp.callback_query(F.data == "tut_back_os")
async def tutorial_back_os_callback(
    callback: CallbackQuery,
):
    try:
        await callback.message.edit_text(
            "📚 <b>آموزش اتصال</b>\n\n"
            "سیستم‌عامل دستگاه خودت را انتخاب کن:",
            reply_markup=tutorial_os_keyboard(),
            parse_mode="HTML",
        )
    except Exception:
        pass

    await callback.answer()


@dp.callback_query(F.data.startswith("tut_client:"))
async def tutorial_client_callback(
    callback: CallbackQuery,
):
    _, os_key, client_key = callback.data.split(":")

    os_data = TUTORIAL_STRUCTURE.get(os_key)

    if os_data is None or client_key not in os_data["clients"]:
        await callback.answer(
            "کلاینت پیدا نشد.",
            show_alert=True,
        )
        return

    client_label = os_data["clients"][client_key]

    video = get_tutorial_video(os_key, client_key)

    if video is None:
        await callback.answer(
            "🎬 ویدیوی آموزشی این کلاینت هنوز "
            "توسط ادمین ثبت نشده است.",
            show_alert=True,
        )
        return

    try:
        await bot.copy_message(
            chat_id=callback.from_user.id,
            from_chat_id=video["chat_id"],
            message_id=video["message_id"],
        )

        await callback.message.answer(
            f"📚 ویدیوی آموزش اتصال "
            f"«{os_data['label']} - {client_label}» "
            "ارسال شد.",
            reply_markup=get_main_keyboard(),
        )

    except Exception as error:
        print(
            "خطا در ارسال ویدیوی آموزشی:",
            error,
        )

        await callback.message.answer(
            "❌ خطا در ارسال ویدیو. با پشتیبانی تماس بگیر.",
            reply_markup=get_main_keyboard(),
        )

    await callback.answer()


@dp.message(F.text == HOME_BUTTONS["panel-reseller"])
async def reseller_panel_handler(message: Message):
    """'پنل نمایندگی': an admin-authored text plus the support contact."""
    save_user(message.from_user)
    text = reseller_panel_text()
    support_label = support_identity()
    if support_label:
        link = f"https://t.me/{support_label.lstrip('@')}"
        text += f'\n<a href="{html.escape(link)}">{html.escape(support_label)}</a>'
    await message.answer(
        text,
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


def support_identity() -> str:
    """The identity behind the support button, read from DB settings then env."""
    db_val = (get_bot_setting("support_username", "") or "").strip()
    if db_val:
        return db_val
    username = os.getenv("SUPPORT_USERNAME", "").strip() or str(SUPPORT_USERNAME or "").strip()
    support_id = os.getenv("SUPPORT_ID", "").strip()
    return username or support_id


@dp.message(F.text == "🆘 پشتیبانی")
async def support_handler(
    message: Message,
):
    support_label = support_identity()
    if support_label:
        link = f"https://t.me/{support_label.lstrip('@')}"
        await message.answer(
            "🆘 <b>پشتیبانی</b>\n\n"
            "برای پشتیبانی به این پیام مستقیم بده:\n"
            f'<a href="{html.escape(link)}">{html.escape(support_label)}</a>',
            reply_markup=get_main_keyboard(),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    await message.answer(
        "🆘 پشتیبانی هنوز تنظیم نشده است؛ بعداً دوباره امتحان کن.",
        reply_markup=get_main_keyboard(),
    )


# =========================================================
# حساب کاربری
# =========================================================

@dp.message(F.text == "👤 حساب کاربری")
async def account_handler(
    message: Message,
    actor=None,
):
    user = actor or message.from_user
    user_id = user.id
    save_user(user)

    username = (
        f"@{user.username}"
        if user.username
        else "بدون یوزرنیم"
    )

    user_row = get_user(user_id)
    balance = float(user_row["balance"]) if user_row else 0.0

    await message.answer(
        "👤 <b>حساب کاربری</b>\n\n"
        f"🆔 آیدی: "
        f"<code>{user_id}</code>\n"
        f"👤 نام: "
        f"{html.escape(user.first_name or '')}\n"
        f"🔗 یوزرنیم: "
        f"{html.escape(username)}\n\n"
        f"👛 موجودی کیف پول: "
        f"<b>{balance:,.0f}</b> تومان",
        reply_markup=account_panel_keyboard(),
        parse_mode="HTML",
    )


# =========================================================
# شارژ کیف پول توسط کاربر
# =========================================================

@dp.callback_query(F.data == "topup_start")
async def topup_start_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    save_user(callback.from_user)

    await state.set_state(
        UserStates.waiting_topup_amount
    )

    await callback.message.answer(
        "💰 مبلغی که می‌خواهی به کیف پول خود شارژ کنی "
        "را به تومان ارسال کن:",
        reply_markup=cancel_keyboard,
    )

    await callback.answer()


@dp.message(UserStates.waiting_topup_amount)
async def receive_topup_amount(
    message: Message,
    state: FSMContext,
):
    if message.text == "❌ لغو":
        await state.clear()

        await message.answer(
            "شارژ کیف پول لغو شد.",
            reply_markup=get_main_keyboard(),
        )
        return

    value = (
        message.text.strip().replace(",", "")
        if message.text
        else ""
    )

    try:
        amount = Decimal(value)
    except InvalidOperation:
        await message.answer(
            "مبلغ واردشده معتبر نیست. دوباره ارسال کن."
        )
        return

    if amount <= 0:
        await message.answer(
            "مبلغ باید بیشتر از صفر باشد."
        )
        return

    await state.clear()

    topup = create_topup_request(
        telegram_id=message.from_user.id,
        amount=float(amount),
    )

    await message.answer(
        "💳 <b>شارژ کیف پول با کارت‌به‌کارت</b>\n\n"
        f"💰 مبلغ: "
        f"<b>{float(topup['amount']):,.0f}</b> تومان\n\n"
        "لطفاً مبلغ دقیق را به شماره کارت زیر "
        "کارت‌به‌کارت کن:\n\n"
        f"💳 شماره کارت:\n"
        f"<code>{html.escape(card_details()[0])}</code>\n\n"
        f"👤 به نام: "
        f"<b>{html.escape(card_details()[1])}</b>\n\n"
        "بعد از انجام کارت‌به‌کارت، روی دکمه "
        "«ارسال رسید پرداخت» بزن و عکس رسید را ارسال کن.\n\n"
        + review_timer_text("شارژ"),
        reply_markup=topup_payment_keyboard(
            topup["id"]
        ),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("send_topup_receipt:"))
async def send_topup_receipt_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    topup_id = int(callback.data.split(":")[1])

    topup = get_topup(topup_id)

    if topup is None:
        await callback.answer(
            "درخواست پیدا نشد.",
            show_alert=True,
        )
        return

    if topup["telegram_id"] != callback.from_user.id:
        await callback.answer(
            "این درخواست متعلق به شما نیست.",
            show_alert=True,
        )
        return

    if topup["status"] != "pending_payment":
        await callback.answer(
            "این درخواست قبلاً رسید گرفته یا بررسی شده است.",
            show_alert=True,
        )
        return

    await state.set_state(
        UserStates.waiting_topup_proof
    )

    await state.update_data(topup_id=topup_id)

    await callback.message.answer(
        "📤 <b>حالا رسید پرداخت را ارسال کن.</b>\n\n"
        "می‌توانی عکس رسید کارت‌به‌کارت را بفرستی.\n"
        "اگر عکس نداری، متن رسید شامل مبلغ، "
        "زمان واریز و چهار رقم آخر کارت را ارسال کن.\n"
        "برای انصراف، «❌ لغو» را بفرست.",
        reply_markup=cancel_keyboard,
        parse_mode="HTML",
    )

    await callback.answer()


@dp.callback_query(F.data.startswith("cancel_topup:"))
async def cancel_topup_callback(
    callback: CallbackQuery,
    state: FSMContext,
):
    topup_id = int(callback.data.split(":")[1])

    topup = get_topup(topup_id)

    if topup is None:
        await callback.answer(
            "درخواست پیدا نشد.",
            show_alert=True,
        )
        return

    if topup["telegram_id"] != callback.from_user.id:
        await callback.answer(
            "این درخواست متعلق به شما نیست.",
            show_alert=True,
        )
        return

    cancelled = cancel_topup(
        topup_id=topup_id,
        telegram_id=callback.from_user.id,
    )

    if not cancelled:
        await callback.answer(
            "این درخواست قابل لغو نیست.",
            show_alert=True,
        )
        return

    await state.clear()

    await callback.message.answer(
        "❌ درخواست شارژ لغو شد.",
        reply_markup=get_main_keyboard(),
    )

    await callback.answer("لغو شد.")


async def send_topup_to_admins(topup_id: int):
    topup = get_topup(topup_id)

    if topup is None:
        return

    username_text = "بدون یوزرنیم"

    connection = get_db()

    user = connection.execute(
        """
        SELECT *
        FROM users
        WHERE telegram_id = ?
        """,
        (topup["telegram_id"],),
    ).fetchone()

    connection.close()

    if user and user["username"]:
        username_text = "@" + html.escape(user["username"])

    proof_text = html.escape(
        topup["proof_text"] or "بدون توضیح"
    )

    admin_text = (
        "👛 <b>درخواست شارژ کیف پول جدید</b>\n\n"
        f"🧾 شماره درخواست: "
        f"<code>{topup['id']}</code>\n"
        f"🆔 آیدی کاربر: "
        f"<code>{topup['telegram_id']}</code>\n"
        f"👤 یوزرنیم: {username_text}\n"
        f"💰 مبلغ: "
        f"<b>{topup['amount']:,.0f}</b> تومان\n"
        f"📝 توضیحات رسید:\n{proof_text}\n\n"
        f"⏰ پایان زمان بررسی: "
        f"<code>{topup['expires_at']}</code>"
    )

    for admin_id in admin_ids_for_notifications():
        try:
            if (
                topup["proof_type"] == "photo"
                and topup["proof_file_id"]
            ):
                await bot.send_photo(
                    chat_id=admin_id,
                    photo=topup["proof_file_id"],
                    caption=admin_text,
                    parse_mode="HTML",
                    reply_markup=admin_topup_keyboard(
                        topup_id
                    ),
                )
            else:
                await bot.send_message(
                    chat_id=admin_id,
                    text=admin_text,
                    parse_mode="HTML",
                    reply_markup=admin_topup_keyboard(
                        topup_id
                    ),
                )

        except Exception as error:
            print(
                "خطا در ارسال درخواست شارژ برای ادمین:",
                error,
            )


@dp.message(
    UserStates.waiting_topup_proof,
    F.photo,
)
async def receive_topup_photo_receipt(
    message: Message,
    state: FSMContext,
):
    data = await state.get_data()

    topup_id = data.get("topup_id")

    if not topup_id:
        await state.clear()

        await message.answer(
            "درخواست فعالی برای ارسال رسید وجود ندارد.",
            reply_markup=get_main_keyboard(),
        )
        return

    topup = get_topup(topup_id)

    if topup is None:
        await state.clear()

        await message.answer(
            "درخواست پیدا نشد.",
            reply_markup=get_main_keyboard(),
        )
        return

    if topup["telegram_id"] != message.from_user.id:
        await message.answer(
            "این درخواست متعلق به شما نیست."
        )
        return

    if topup["status"] != "pending_payment":
        await state.clear()

        await message.answer(
            "این درخواست قبلاً رسید گرفته یا بررسی شده است.",
            reply_markup=get_main_keyboard(),
        )
        return

    file_id = message.photo[-1].file_id
    caption = message.caption or ""

    updated = update_topup_proof(
        topup_id=topup_id,
        proof_type="photo",
        proof_file_id=file_id,
        proof_text=caption,
    )

    if not updated:
        await state.clear()

        await message.answer(
            "رسید این درخواست قبلاً ثبت شده است.",
            reply_markup=get_main_keyboard(),
        )
        return

    await state.clear()

    await message.answer(
        "✅ متن رسید دریافت شد.\n\n"
        "رسید برای ادمین ارسال شد. لطفا تا تایید رسید منتظر بمانید."
        " .بعد از تایید اشتراک خودکار برای شما ارسال میشود",
        reply_markup=get_main_keyboard(),
    )

    await send_topup_to_admins(topup_id)


@dp.message(
    UserStates.waiting_topup_proof,
    F.text,
)
async def receive_topup_text_receipt(
    message: Message,
    state: FSMContext,
):
    if message.text == "❌ لغو":
        await state.clear()

        await message.answer(
            "ارسال رسید لغو شد.",
            reply_markup=get_main_keyboard(),
        )
        return

    data = await state.get_data()

    topup_id = data.get("topup_id")

    if not topup_id:
        await state.clear()

        await message.answer(
            "درخواست فعالی برای ارسال رسید وجود ندارد.",
            reply_markup=get_main_keyboard(),
        )
        return

    topup = get_topup(topup_id)

    if topup is None:
        await state.clear()

        await message.answer(
            "درخواست پیدا نشد.",
            reply_markup=get_main_keyboard(),
        )
        return

    if topup["telegram_id"] != message.from_user.id:
        await message.answer(
            "این درخواست متعلق به شما نیست."
        )
        return

    if topup["status"] != "pending_payment":
        await state.clear()

        await message.answer(
            "این درخواست قبلاً رسید گرفته یا بررسی شده است.",
            reply_markup=get_main_keyboard(),
        )
        return

    proof_text = message.text.strip()

    if len(proof_text) < 3:
        await message.answer(
            "متن رسید معتبر نیست. جزئیات واریز را ارسال کن."
        )
        return

    updated = update_topup_proof(
        topup_id=topup_id,
        proof_type="text",
        proof_text=proof_text,
    )

    if not updated:
        await state.clear()

        await message.answer(
            "رسید این درخواست قبلاً ثبت شده است.",
            reply_markup=get_main_keyboard(),
        )
        return

    await state.clear()

    await message.answer(
        "✅ متن رسید دریافت شد.\n\n"
        "رسید برای ادمین ارسال شد. بعد از تأیید ادمین، "
        "کیف پول شما شارژ می‌شود.",
        reply_markup=get_main_keyboard(),
    )

    await send_topup_to_admins(topup_id)


# =========================================================
# تأیید / رد شارژ کیف پول توسط ادمین
# =========================================================

@dp.callback_query(F.data.startswith("approve_topup:"))
async def approve_topup_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "شما ادمین نیستید.",
            show_alert=True,
        )
        return

    topup_id = int(callback.data.split(":")[1])

    try:
        result = approve_topup(
            topup_id=topup_id,
            approved_by=callback.from_user.id,
        )

    except Exception as error:
        print(
            "خطا هنگام تأیید شارژ:",
            error,
        )

        await callback.answer(
            "خطا هنگام تأیید شارژ.",
            show_alert=True,
        )
        return

    if not result["success"]:
        await callback.answer(
            result["message"],
            show_alert=True,
        )
        return

    try:
        await bot.send_message(
            result["telegram_id"],
            "✅ <b>کیف پول شما شارژ شد.</b>\n\n"
            f"💰 مبلغ: "
            f"<b>{result['amount']:,.0f}</b> تومان\n"
            f"👛 موجودی جدید: "
            f"<b>{result['new_balance']:,.0f}</b> تومان",
            parse_mode="HTML",
            reply_markup=get_main_keyboard(),
        )

    except Exception as error:
        print(
            "خطا در اطلاع‌رسانی شارژ به کاربر:",
            error,
        )

    try:
        await callback.message.edit_reply_markup(
            reply_markup=None
        )
    except Exception:
        pass

    await callback.message.answer(
        f"✅ درخواست شارژ شماره "
        f"<code>{topup_id}</code> تأیید شد.",
        parse_mode="HTML",
    )

    await callback.answer("شارژ تأیید شد.")


@dp.callback_query(F.data.startswith("reject_topup:"))
async def reject_topup_callback(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "شما ادمین نیستید.",
            show_alert=True,
        )
        return

    topup_id = int(callback.data.split(":")[1])

    rejected = reject_topup(
        topup_id=topup_id,
        admin_id=callback.from_user.id,
    )

    if not rejected:
        await callback.answer(
            "این درخواست قبلاً بررسی شده است.",
            show_alert=True,
        )
        return

    topup = get_topup(topup_id)

    if topup:
        try:
            await bot.send_message(
                topup["telegram_id"],
                "❌ رسید شارژ کیف پول شما رد شد.\n\n"
                "اگر فکر می‌کنی اشتباهی رخ داده، "
                "با پشتیبانی تماس بگیر.",
                reply_markup=get_main_keyboard(),
            )
        except Exception as error:
            print(
                "خطا در ارسال پیام رد شارژ:",
                error,
            )

    try:
        await callback.message.edit_reply_markup(
            reply_markup=None
        )
    except Exception:
        pass

    await callback.message.answer(
        f"❌ درخواست شارژ شماره "
        f"<code>{topup_id}</code> رد شد.",
        parse_mode="HTML",
    )

    await callback.answer("رد شد.")


def ensure_port_is_free(host: str, port: int) -> None:
    """Fail with a clear message before uvicorn does.

    uvicorn reacts to a bind failure with SystemExit, which is a BaseException:
    it bypasses every `except Exception` and kills the process with code 3,
    so a supervisor restarts it in a loop with no explanation.
    """
    family = socket.AF_INET6 if ":" in (host or "") else socket.AF_INET
    target = host or ("::" if family == socket.AF_INET6 else "0.0.0.0")
    try:
        addrinfo = socket.getaddrinfo(None if target in ("0.0.0.0", "::") else target, port, family, socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise RuntimeError(f"آدرس وب‌پنل ({host}) معتبر نیست: {error}") from error
    for family, kind, proto, _canonname, address in addrinfo:
        probe = socket.socket(family, kind, proto)
        try:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(address)
        except OSError as error:
            raise RuntimeError(
                f"پنل وب روی {target}:{port} بالا نیامد؛ این پورت اشغال است یا قابل استفاده نیست ({error.strerror or error}). "
                "WEB_PORT را در .env عوض کن یا برنامه‌ای که این پورت را گرفته ببند."
            ) from error
        finally:
            probe.close()


async def main():
    if not bot:
        raise RuntimeError("BOT_TOKEN is required when starting the Telegram bot.")
    init_database()
    global main_keyboard
    main_keyboard = get_main_keyboard()
    load_extra_admins()

    auto_worker = asyncio.create_task(
        auto_approve_worker()
    )

    backup_task = asyncio.create_task(
        backup_worker()
    )

    web_server = None
    web_task = None
    if os.getenv("WEB_WITH_BOT", "1") == "1":
        import uvicorn
        web_config = uvicorn.Config(
            app,
            host=os.getenv("WEB_HOST", "127.0.0.1"),
            port=int(os.getenv("WEB_PORT", "8090")),
            log_level="info",
        )
        ensure_port_is_free(web_config.host, web_config.port)
        web_server = uvicorn.Server(web_config)
        web_task = asyncio.create_task(web_server.serve())

    try:
        # اجرای محلی با polling با webhook هم‌زمان نمی‌شود.
        # webhook قبلی را پاک می‌کنیم و پیام‌های معوقه را نگه می‌داریم.
        await set_bot_commands(bot)
        webhook_ready = await delete_webhook_with_retry(bot, attempts=3, base_delay=2)
        if webhook_ready:
            print("Telegram webhook cleared.", flush=True)
        else:
            print("Telegram is currently unreachable; polling will continue and retry.", flush=True)
        print("Bot started...", flush=True)

        # اطلاع‌رسانی راه‌اندازی موفق به سوپرادمین‌ها (مقادیر حساس را شامل نمی‌شود).
        asyncio.create_task(notify_admins_startup(bot))

        await dp.start_polling(bot)

    finally:
        await close_panel_clients()
        if web_server:
            web_server.should_exit = True
        if web_task:
            web_task.cancel()
        auto_worker.cancel()
        backup_task.cancel()

        for task in (auto_worker, backup_task, web_task):
            if task:
                try:
                    await task
                except asyncio.CancelledError:
                    pass


if __name__ == "__main__":
    import asyncio
    import uvicorn
    if os.getenv("WEB_ONLY", "0") == "1":
        uvicorn.run(app, host=os.getenv("WEB_HOST", "127.0.0.1"), port=int(os.getenv("WEB_PORT", "8090")))
    else:
        asyncio.run(main())