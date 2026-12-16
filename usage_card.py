"""Subscription usage card: liquid ring gauge on layered blue glass.

Pure Pillow. Canvas is 1080x1440 logical px (1330 tall without a notice),
drawn at 2x and downscaled with LANCZOS.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import os
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import jdatetime
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageFont, features

try:
    from texts import t as tr
except Exception:
    def tr(key: str, **kwargs: Any) -> str:
        return kwargs.get("default", key)

RENDER_SCALE = 2
S = RENDER_SCALE
WIDTH = 1080
FINAL_W = WIDTH
HEIGHT = 1440
FINAL_H = HEIGHT
HEIGHT_NO_NOTICE = 1330
MAX_PNG_BYTES = 1_000_000
CACHE_TTL = 60.0
CACHE_MAX = 128
TELEGRAM_COPY_TEXT_LIMIT = 256
BASE_DIR = Path(__file__).resolve().parent
RAQM = features.check("raqm")
_HAS_RAQM = RAQM
GB = 1024 ** 3
CUSTOM_LOGO_STEM = "usage_card_logo"
CUSTOM_LOGO_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")

_LABELS = {
    "fa": {
        "active": "فعال",
        "warning": "رو به اتمام",
        "danger": "اتمام حجم",
        "limited": "اتمام حجم",
        "expired": "منقضی",
        "disabled": "غیرفعال",
        "hello": "سلام",
        "used": "مصرف‌شده",
        "total": "حجم کل",
        "time": "اعتبار",
        "left": "{} باقی‌مانده",
        "unlimited": "نامحدود",
        "quota": "حجم مصرفی",
    },
    "en": {
        "active": "Active",
        "warning": "Running low",
        "danger": "Data used up",
        "limited": "Data used up",
        "expired": "Expired",
        "disabled": "Disabled",
        "hello": "Hi",
        "used": "Used",
        "total": "Total data",
        "time": "Validity",
        "left": "{} left",
        "unlimited": "Unlimited",
        "quota": "data plan",
    },
}


@dataclass
class CardSettings:
    enabled: bool = True
    notice_text: str = "روزانه آپدیت می‌شود"
    show_logo: bool = True
    show_lang_chip: bool = False
    lang_code: str = "FA"
    digits: str = "fa"
    calendar: str = "jalali"
    brand_name: str = ""
    brand_is_explicit: bool = False
    accent_color: str = ""
    logo_path: str | None = None
    tz_name: str = "Asia/Tehran"
    language: str = "fa"  # card labels: "fa" or "en"


@dataclass
class CardTheme:
    bg_top: tuple[int, int, int] = (17, 78, 128)
    bg_mid: tuple[int, int, int] = (14, 47, 96)
    bg_bot: tuple[int, int, int] = (16, 78, 150)
    cyan_start: tuple[int, int, int] = (92, 232, 255)
    cyan_end: tuple[int, int, int] = (0, 142, 250)
    cyan_glow: tuple[int, int, int] = (38, 196, 255)
    warn_start: tuple[int, int, int] = (255, 207, 64)
    warn_end: tuple[int, int, int] = (249, 115, 22)
    warn_glow: tuple[int, int, int] = (245, 158, 11)
    danger_start: tuple[int, int, int] = (255, 134, 150)
    danger_end: tuple[int, int, int] = (232, 52, 78)
    danger_glow: tuple[int, int, int] = (244, 63, 94)
    muted_start: tuple[int, int, int] = (190, 204, 220)
    muted_end: tuple[int, int, int] = (112, 130, 154)
    glass_tint: tuple[int, int, int] = (10, 52, 108)
    glass_alpha: int = 150
    text_main: tuple[int, int, int] = (255, 255, 255)
    text_muted: tuple[int, int, int] = (200, 224, 248)


@dataclass
class UsageCardData:
    config_id: int | str
    username: str
    used_bytes: float = 0.0
    total_bytes: float = 0.0
    expiry_ms: int = 0
    status: str = "active"
    service_name: str = ""
    now_ms: int | None = None


# ---------------------------------------------------------------- formatting

_FA_DIGITS = str.maketrans("0123456789.,", "۰۱۲۳۴۵۶۷۸۹٫٬")
_EN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٫٬", "0123456789.,")


def to_persian_digits(value, enabled: bool = True) -> str:
    if not enabled:
        return str(value)
    return str(value).translate(_FA_DIGITS)


def format_decimal(value: float, digits: str = "fa", decimals: int = 1) -> str:
    text = f"{float(value):.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if digits == "fa":
        text = to_persian_digits(text.replace(".", "٫"), enabled=True)
    return text


def format_volume_value_unit(num_bytes: float, digits: str = "fa", lang: str = "fa") -> tuple[str, str]:
    size = max(0.0, float(num_bytes or 0))
    if size >= 1024 ** 4:
        value, unit, decimals = size / 1024 ** 4, ("ترابایت", "TB"), 2
    elif size >= GB or size == 0:
        value, unit, decimals = size / GB, ("گیگابایت", "GB"), 1 if size >= 10 * GB else 2
    else:
        value = max(1.0, round(size / 1024 ** 2))
        unit, decimals = ("مگابایت", "MB"), 0
    return format_decimal(value, digits, decimals), unit[0 if lang == "fa" else 1]


def format_volume_compact(num_bytes: float, digits: str = "fa", lang: str = "fa") -> str:
    return " ".join(format_volume_value_unit(num_bytes, digits, lang))


def format_expiry_info(
    expiry_ms: int,
    now_ms: int | None = None,
    calendar: str = "jalali",
    digits: str = "fa",
    tz_name: str = "Asia/Tehran",
    lang: str = "fa",
) -> tuple[str, str, bool]:
    """Return (days_label, date_label, is_expired)."""
    fa = lang == "fa"
    if not expiry_ms or expiry_ms == 0:
        return ("نامحدود" if fa else "Unlimited", "", False)
    # 3x-ui negative duration represents on-hold days after first connection (-N * 86400000)
    if expiry_ms < 0:
        hold_days = max(1, int(round(abs(expiry_ms) / 86_400_000)))
        count = format_decimal(hold_days, digits, 0)
        return (f"{count} روز" if fa else f"{count} {'day' if hold_days == 1 else 'days'}", "", False)
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone(timedelta(hours=3, minutes=30))
    try:
        when = datetime.fromtimestamp(expiry_ms / 1000, tz)
    except (OverflowError, OSError, ValueError):
        return ("نامحدود" if fa else "Unlimited", "", False)
    date = when.strftime("%Y/%m/%d")
    if calendar == "jalali":
        try:
            date = jdatetime.date.fromgregorian(date=when.date()).strftime("%Y/%m/%d")
        except Exception:
            pass
    if digits == "fa":
        date = to_persian_digits(date, enabled=True)
    expired = expiry_ms <= now_ms
    days = 0 if expired else math.ceil((expiry_ms - now_ms) / 86_400_000)
    count = format_decimal(days, digits, 0)
    if expired:
        label = "منقضی شده" if fa else "Ended"
    else:
        label = f"{count} روز" if fa else f"{count} {'day' if days == 1 else 'days'}"
    return (label, date, expired)


_ARABIC = re.compile(r"[\u0621-\u064A\u066E-\u06D3\u06FA-\u06FF\uFB50-\uFDFF\uFE70-\uFEFC]")
_NON_LETTER_ARABIC = frozenset(
    {0x066A, 0x066B, 0x066C, 0x066D, 0x06DD, 0x06E9, 0x06EE, 0x06EF, 0x200C}
    | set(range(0x0660, 0x066A))
    | set(range(0x06F0, 0x06FA))
)


def _has_arabic_or_persian(text: str) -> bool:
    return bool(_ARABIC.search(text))


def _needs_rtl_direction(text: str) -> bool:
    """True only when text contains Arabic/Persian letters (pure numbers/dates keep LTR order)."""
    for ch in text:
        code = ord(ch)
        if code in _NON_LETTER_ARABIC:
            continue
        if 0x0600 <= code <= 0x06FF or 0x0750 <= code <= 0x077F or 0xFB50 <= code <= 0xFDFF or 0xFE70 <= code <= 0xFEFF:
            return True
    return False


def _strip_unrenderable_emoji(text: str) -> str:
    """Strip high-plane emoji / ZWJ / dingbats that Vazirmatn cannot render (prevents tofu boxes)."""
    out = []
    for ch in text:
        cp = ord(ch)
        if cp >= 0x1F000 or cp in (0xFE0F, 0x200D, 0x20E3):
            continue
        if 0x2600 <= cp <= 0x27BF:
            continue
        out.append(ch)
    return " ".join("".join(out).split())


def shape_rtl(text: str) -> str:
    """Return text ready for draw.text(). Raqm shapes natively, so logical text is returned."""
    text = _strip_unrenderable_emoji(str(text or ""))
    if not text:
        return ""
    if RAQM or not _ARABIC.search(text):
        return text
    import arabic_reshaper
    from bidi.algorithm import get_display
    return get_display(arabic_reshaper.reshape(text))


def truncate_text(text: str, max_chars: int = 32) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= max_chars else text[: max(0, max_chars - 1)].rstrip() + "…"


# ---------------------------------------------------------------- palette

def _mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _parse_hex(value: str):
    value = str(value or "").strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return None
    return ImageColor.getrgb(value)


def choose_palette(
    remaining_ratio: float | None,
    status: str,
    theme: CardTheme | None = None,
    accent_override: str = "",
) -> dict:
    t = theme or CardTheme()
    s = str(status or "active").lower()
    if s in ("disabled", "inactive", "suspended"):
        key, mode, start, end, glow = "disabled", "disabled", t.muted_start, t.muted_end, t.muted_end
        status_color = t.muted_start
    elif s == "expired":
        key, mode, start, end, glow = "expired", "danger", t.danger_start, t.danger_end, t.danger_glow
        status_color = t.danger_end
    elif s in ("limited", "exceeded", "danger") or (remaining_ratio is not None and remaining_ratio <= 0):
        key, mode, start, end, glow = "limited", "danger", t.danger_start, t.danger_end, t.danger_glow
        status_color = t.warn_end
    elif s in ("warning", "near_limit") or (remaining_ratio is not None and remaining_ratio <= 0.20):
        key, mode, start, end, glow = "warning", "warn", t.warn_start, t.warn_end, t.warn_glow
        status_color = t.warn_end
    else:
        key, mode, start, end, glow = "active", "cyan", t.cyan_start, t.cyan_end, t.cyan_glow
        status_color = (34, 197, 94)
        accent = _parse_hex(accent_override)
        if accent:
            mode = "custom"
            start, end, glow = _mix(accent, (255, 255, 255), 0.45), accent, accent
    return {
        "mode": mode,
        "status_key": key,
        "start": start,
        "end": end,
        "arc_start": start,
        "arc_end": end,
        "danger_end": t.danger_end,
        "glow": glow,
        "status_color": status_color,
    }


# ---------------------------------------------------------------- settings & logo path

def _default_logo_root() -> Path:
    bot_mod = sys.modules.get("bot")
    bot_db = getattr(bot_mod, "DATABASE_FILE", None) if bot_mod is not None else None
    if bot_db:
        return Path(bot_db).resolve().parent
    db_env = os.getenv("DATABASE_FILE", "").strip()
    if db_env:
        return Path(db_env).resolve().parent
    return BASE_DIR


def find_custom_logo_path(base_dir: Path | str | None = None) -> Path | None:
    """Return the persisted custom uploaded usage-card logo path if one exists."""
    root = Path(base_dir) if base_dir is not None else _default_logo_root()
    for ext in CUSTOM_LOGO_SUFFIXES:
        candidate = root / f"{CUSTOM_LOGO_STEM}{ext}"
        if candidate.is_file():
            return candidate
    return None


def _as_bool(value, default: bool) -> bool:
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_card_settings_from_db(get_setting_fn, default_brand_fn=None) -> tuple[CardSettings, str]:
    """Return (CardSettings, settings_version) from bot_settings."""
    def get(key, default=None):
        try:
            return get_setting_fn(key, default)
        except TypeError:
            try:
                return get_setting_fn(key)
            except Exception:
                return default
        except Exception:
            return default

    base = CardSettings()
    explicit_brand = str(get("usage_card_brand_name", "") or "").strip()
    fallback_brand = str(default_brand_fn() or "").strip() if callable(default_brand_fn) else ""
    brand = explicit_brand or fallback_brand

    notice_raw = get("usage_card_notice_text", base.notice_text)
    notice = base.notice_text if notice_raw is None else str(notice_raw).strip()

    digits = str(get("usage_card_digits", base.digits) or base.digits).strip().lower()
    if digits not in ("fa", "en"):
        digits = "fa"
    calendar = str(get("usage_card_calendar", base.calendar) or base.calendar).strip().lower()
    if calendar not in ("jalali", "gregorian"):
        calendar = "jalali"
    accent = str(get("usage_card_accent_color", "") or "").strip()
    version = str(get("usage_card_version", "1") or "1").strip() or "1"

    custom_logo = find_custom_logo_path()
    settings = CardSettings(
        enabled=_as_bool(get("usage_card_enabled", "1"), True),
        notice_text=notice,
        show_logo=_as_bool(get("usage_card_show_logo", "1"), True),
        show_lang_chip=_as_bool(get("usage_card_show_lang_chip", "0"), False),
        lang_code="FA" if digits == "fa" else "EN",
        digits=digits,
        calendar=calendar,
        brand_name=brand,
        brand_is_explicit=bool(explicit_brand),
        accent_color=accent,
        logo_path=str(custom_logo) if custom_logo else None,
    )
    return settings, version


def _coerce(cls, value):
    if isinstance(value, cls):
        return value
    names = {f.name for f in fields(cls)}
    kwargs = {k: v for k, v in (value or {}).items() if k in names}
    if cls is UsageCardData:
        kwargs.setdefault("config_id", 0)
        kwargs.setdefault("username", "")
    return cls(**kwargs)


# ---------------------------------------------------------------- drawing primitives

@lru_cache(maxsize=256)
def _font(size: int, bold: bool = False):
    name = "Vazirmatn-Bold.ttf" if bold else "Vazirmatn-Regular.ttf"
    for path in (BASE_DIR / "fonts" / name, Path.cwd() / "fonts" / name):
        if path.is_file():
            return ImageFont.truetype(str(path), size * S)
    return ImageFont.load_default()


def _text_kwargs(text: str) -> dict:
    if not RAQM:
        return {}
    if _needs_rtl_direction(text):
        return {"direction": "rtl", "language": "fa"}
    return {}


def _text_bbox(draw: ImageDraw.ImageDraw, text: str, font) -> tuple[float, float, float, float]:
    return draw.textbbox((0, 0), shape_rtl(text), font=font, **_text_kwargs(text))


def _width(text: str, font) -> float:
    shaped = shape_rtl(text)
    return font.getlength(shaped, **_text_kwargs(text)) / S


def _fit_font(text: str, max_width: float, size: int, min_size: int = 24, bold: bool = False):
    """Shrink, then ellipsize. Returns (font, text)."""
    text = " ".join(str(text or "").split())
    while size > min_size and _width(text, _font(size, bold)) > max_width:
        size -= 2
    font = _font(size, bold)
    if _width(text, font) > max_width:
        while len(text) > 1 and _width(text + "…", font) > max_width:
            text = text[:-1]
        text = text.rstrip() + "…"
    return font, text


def _text(draw, x, y, text, font, fill, anchor="mm"):
    draw.text((x * S, y * S), shape_rtl(text), font=font, fill=fill, anchor=anchor, **_text_kwargs(text))


def _box(box):
    return [v * S for v in box]


def _gradient(size, stops) -> Image.Image:
    """Vertical gradient from [(position, rgb), ...]."""
    column = Image.new("RGB", (1, 256))
    for i in range(256):
        p = i / 255
        for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
            if p0 <= p <= p1:
                column.putpixel((0, i), _mix(c0, c1, (p - p0) / (p1 - p0)))
                break
    return column.resize(size, Image.Resampling.BILINEAR)


def _glow(img, mask, color, radius, strength):
    """Soft halo of `mask`, blurred at 1/8 size to stay fast."""
    small = mask.resize((max(1, mask.width // 8), max(1, mask.height // 8)), Image.Resampling.BILINEAR)
    small = small.filter(ImageFilter.GaussianBlur(radius * S / 8)).point(lambda v: int(v * strength))
    img.paste(color, (0, 0), small.resize(mask.size, Image.Resampling.BILINEAR))


def _layer(img, painter):
    """Draw translucent shapes with proper alpha compositing."""
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    painter(ImageDraw.Draw(overlay))
    img.paste(overlay, (0, 0), overlay)


def _background(theme, height, palette):
    size = (WIDTH * S, height * S)
    img = _gradient(size, [(0, theme.bg_top), (0.45, theme.bg_mid), (1, theme.bg_bot)])
    for (cx, cy, r), color, strength in (
        ((930, 130, 300), (32, 148, 204), 0.75),
        ((80, height - 80, 330), (24, 112, 205), 0.70),
        ((540, 660, 330), palette["end"], 0.22),
    ):
        mask = Image.new("L", size, 0)
        ImageDraw.Draw(mask).ellipse(_box((cx - r, cy - r, cx + r, cy + r)), fill=255)
        _glow(img, mask, color, 130, strength)

    def waves(d):
        for base, amp, phase, alpha in ((height - 92, 30, 0.3, 45), (height - 55, 24, 2.4, 60)):
            pts = [(x * S, (base + amp * math.sin(x / 165 + phase)) * S) for x in range(-10, WIDTH + 21, 10)]
            d.polygon(pts + [(WIDTH * S, height * S), (0, height * S)], fill=(*palette["end"], alpha))
            d.line(pts, fill=(*palette["start"], alpha + 70), width=3 * S, joint="curve")

    _layer(img, waves)
    return img


def _glass(img, box, radius, theme):
    x0, y0, x1, y1 = _box(box)
    w, h = x1 - x0, y1 - y0
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius * S, fill=255)
    shadow = Image.new("L", img.size, 0)
    shadow.paste(mask, (x0, y0 + 16 * S))
    _glow(img, shadow, (3, 14, 38), 24, 0.45)
    fill = _gradient((w, h), [(0, _mix(theme.glass_tint, (255, 255, 255), 0.10)),
                             (0.3, theme.glass_tint), (1, _mix(theme.glass_tint, (0, 0, 0), 0.12))])
    img.paste(fill, (x0, y0), mask.point(lambda v: v * theme.glass_alpha // 255))
    _layer(img, lambda d: d.rounded_rectangle((x0, y0, x1, y1), radius * S,
                                              outline=(170, 214, 255, 110), width=2 * S))


def _gauge(img, cx, cy, ratio, palette):
    """Liquid tube: the filled arc is the remaining share, clockwise from 12 o'clock."""
    outer, inner = 285, 205
    mid, half = (outer + inner) / 2, (outer - inner) / 2
    ratio = max(0.0, min(1.0, ratio))

    def ring(radius):
        return _box((cx - radius, cy - radius, cx + radius, cy + radius))

    def point(angle, radius):
        a = math.radians(angle - 90)
        return ((cx + radius * math.cos(a)) * S, (cy + radius * math.sin(a)) * S)

    empty_tint = palette["start"] if palette["status_key"] in ("danger", "limited", "expired") else (190, 225, 255)
    _layer(img, lambda d: (
        d.ellipse(ring(outer), outline=(*empty_tint, 48), width=int(2 * half) * S),
        d.ellipse(ring(outer + 2), outline=(*empty_tint, 100), width=2 * S),
        d.ellipse(ring(inner), outline=(*empty_tint, 100), width=2 * S),
    ))

    if ratio > 0:
        sweep = max(4.0, 360 * ratio)
        mask = Image.new("L", img.size, 0)
        md = ImageDraw.Draw(mask)
        md.arc(ring(outer), -90, -90 + sweep, fill=255, width=int(2 * half) * S)
        if ratio < 0.999:
            for angle in (0, sweep):
                x, y = point(angle, mid)
                md.ellipse((x - half * S, y - half * S, x + half * S, y + half * S), fill=255)
        _glow(img, mask, palette["glow"], 26, 0.85)
        bbox = mask.getbbox()
        if bbox is not None:
            fill = _gradient((bbox[2] - bbox[0], bbox[3] - bbox[1]),
                             [(0, palette["end"]), (1, palette["start"])])
            img.paste(fill, bbox[:2], mask.crop(bbox))

        def ripples(d):
            for offset, amp, freq, phase, alpha, width in ((-12, 11, 11, 0.0, 180, 5),
                                                           (8, 14, 9, 2.0, 105, 4),
                                                           (20, 7, 15, 4.0, 75, 3)):
                pts = [point(a / 2, mid + offset + amp * math.sin(math.radians(a / 2 * freq) + phase))
                       for a in range(0, int(sweep * 2) + 1)]
                d.line(pts, fill=(255, 255, 255, alpha), width=width * S, joint="curve")
            for angle, off, r in ((38, 16, 7), (104, -18, 5), (171, 12, 8), (249, -10, 5), (318, 18, 6)):
                if angle < sweep:
                    x, y = point(angle, mid + off)
                    d.ellipse((x - r * S, y - r * S, x + r * S, y + r * S), fill=(255, 255, 255, 200))

        _layer(img, ripples)

    # inner lens that holds the hero number
    r = inner - 14
    d_px = 2 * r * S
    lens = Image.new("L", (d_px, d_px), 0)
    ImageDraw.Draw(lens).ellipse((0, 0, d_px - 1, d_px - 1), fill=255)
    img.paste(_gradient((d_px, d_px), [(0, (38, 92, 142)), (1, (7, 30, 66))]),
              ((cx - r) * S, (cy - r) * S), lens)
    _layer(img, lambda d: d.ellipse(ring(r), outline=(180, 220, 255, 90), width=2 * S))


# ---------------------------------------------------------------- logo

_SVG_TOKEN = re.compile(r"[A-Za-z]|[-+]?(?:\d*\.\d+|\d+\.?)(?:[eE][-+]?\d+)?")


def _svg_path(d: str) -> list[list[tuple[float, float]]]:
    """Flatten path data to polylines. Arcs are approximated by straight segments."""
    tokens = _SVG_TOKEN.findall(d)
    counts = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}
    paths, cur, pos, start, ctrl, cmd, i = [], [], (0.0, 0.0), (0.0, 0.0), None, "", 0
    while i < len(tokens):
        if tokens[i].isalpha():
            cmd, i = tokens[i], i + 1
        kind, rel = cmd.upper(), cmd.islower()
        if kind == "Z":
            if cur:
                paths.append(cur + [start])
            cur, pos, cmd = [], start, ""
            continue
        n = counts[kind]
        v = [float(x) for x in tokens[i:i + n]]
        i += n
        ox, oy = pos if rel else (0.0, 0.0)
        if kind == "H":
            end = (ox + v[0], pos[1])
        elif kind == "V":
            end = (pos[0], oy + v[0])
        else:
            end = (ox + v[-2], oy + v[-1])
        if kind == "M":
            if len(cur) > 1:
                paths.append(cur)
            cur, start, cmd = [end], end, "l" if rel else "L"
        else:
            cur = cur or [pos]
            if kind in "CSQT":
                mirror = (2 * pos[0] - ctrl[0], 2 * pos[1] - ctrl[1]) if ctrl else pos
                pts = [(ox + v[k], oy + v[k + 1]) for k in range(0, n, 2)]
                if kind in "ST":
                    pts.insert(0, mirror)
                curve = [pos, *pts]
                for step in range(1, 17):
                    t, q = step / 16, curve
                    while len(q) > 1:
                        q = [(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t) for a, b in zip(q, q[1:])]
                    cur.append(q[0])
                ctrl = curve[-2]
            else:
                cur.append(end)
        if kind not in "CSQT":
            ctrl = None
        pos = end
    if len(cur) > 1:
        paths.append(cur)
    return paths


def _rasterize_svg(path: Path, size: int) -> Image.Image | None:
    """Small subset renderer: path, polygon, rect, circle with solid or first-stop fills.
    Returns None for anything it cannot draw faithfully (transforms, strokes only)."""
    root = ET.parse(path).getroot()
    if any("transform" in e.attrib for e in root.iter()):
        return None
    view = [float(x) for x in re.split(r"[ ,]+", root.get("viewBox", "").strip()) if x]
    if len(view) != 4:
        view = [0, 0, float(root.get("width", "100").rstrip("px")), float(root.get("height", "100").rstrip("px"))]
    vx, vy, vw, vh = view
    scale = size / max(vw, vh)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gradients = {}
    for element in root.iter():
        if element.tag.endswith("Gradient") and len(element):
            stop = element[0]
            match = re.search(r"stop-color:\s*([^;]+)", stop.get("style", ""))
            gradients[element.get("id")] = stop.get("stop-color") or (match.group(1) if match else "#fff")
    parents = {child: parent for parent in root.iter() for child in parent}
    drawn = False
    for element in root.iter():
        tag = element.tag.split("}")[-1]
        get = lambda k: float(element.get(k, 0))
        if tag == "path":
            shapes = _svg_path(element.get("d", ""))
        elif tag == "polygon":
            nums = [float(x) for x in re.split(r"[ ,]+", element.get("points", "").strip())]
            shapes = [list(zip(nums[::2], nums[1::2]))]
        elif tag == "rect":
            x, y, w, h = get("x"), get("y"), get("width"), get("height")
            shapes = [[(x, y), (x + w, y), (x + w, y + h), (x, y + h)]]
        elif tag == "circle":
            shapes = [[(get("cx") + get("r") * math.cos(a / 32 * math.tau),
                        get("cy") + get("r") * math.sin(a / 32 * math.tau)) for a in range(32)]]
        else:
            continue
        node, fill = element, None
        while node is not None and fill is None:
            match = re.search(r"(?:^|;)\s*fill:\s*([^;]+)", node.get("style", ""))
            fill = match.group(1) if match else node.get("fill")
            node = parents.get(node)
        fill = (fill or "#ffffff").strip()
        if fill == "none":
            continue
        if fill.startswith("url("):
            fill = gradients.get(fill[fill.find("#") + 1:].rstrip(")\"' "), "#ffffff")
        color = ImageColor.getrgb("#ffffff" if fill == "currentColor" else fill)[:3]
        mask = Image.new("L", out.size, 0)
        for shape in shapes:
            if len(shape) > 2:
                part = Image.new("L", out.size, 0)
                ImageDraw.Draw(part).polygon(
                    [((x - vx) * scale, (y - vy) * scale) for x, y in shape], fill=255)
                mask = ImageChops.difference(mask, part)
        out.paste((*color, 255), (0, 0), mask)
        drawn = True
    return out if drawn else None


def _logo_file(settings) -> Path | None:
    if settings.logo_path:
        custom = Path(settings.logo_path)
        if custom.is_file():
            return custom
    default_svg = BASE_DIR / "logo.svg"
    return default_svg if default_svg.is_file() else None


def _logo(settings, size: int) -> Image.Image:
    px = size * S
    path = _logo_file(settings)
    if path:
        try:
            if path.suffix.lower() == ".svg":
                art = _rasterize_svg(path, px)
            else:
                art = Image.open(path).convert("RGBA")
            if art:
                art.thumbnail((px, px), Image.Resampling.LANCZOS)
                return art
        except Exception:
            pass  # unreadable logo: fall back to the neutral wave mark
    art = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    d = ImageDraw.Draw(art)
    for i, color in enumerate(((255, 255, 255), (120, 226, 255), (56, 180, 255))):
        pts = [(x, px * (0.30 + 0.2 * i) + px * 0.09 * math.sin(x / px * math.tau))
               for x in range(int(px * 0.08), int(px * 0.92), 4)]
        d.line(pts, fill=color, width=max(2, px // 11), joint="curve")
    return art


# ---------------------------------------------------------------- card sections

def _header(img, draw, theme, settings, rtl):
    """Brand and logo sit on the reading-start side, the language chip on the other."""
    edge = 1016 if rtl else 64
    step = -1 if rtl else 1
    brand = " ".join(settings.brand_name.split())
    if settings.show_logo:
        size = 92 if brand else 112
        art = _logo(settings, size)
        x = edge - size if rtl else edge
        if not brand:
            x = 540 - size // 2
        y = 100 - size // 2
        img.paste(art, (x * S + (size * S - art.width) // 2, y * S + (size * S - art.height) // 2), art)
        edge += step * (size + 22)
    if brand:
        font, brand = _fit_font(brand, 700, 56, 30, True)
        _text(draw, edge, 100, brand, font, theme.text_main, "rm" if rtl else "lm")
    if settings.show_lang_chip and settings.lang_code.strip():
        x0 = 64 if rtl else 900
        _glass(img, (x0, 62, x0 + 116, 138), 24, theme)
        font, code = _fit_font(settings.lang_code.upper(), 90, 34, 24, True)
        _text(ImageDraw.Draw(img), x0 + 58, 100, code, font, theme.text_main)


def _status_pill(img, y, label, palette, theme):
    key = palette["status_key"]
    font = _font(36, True)
    w = int(_width(label, font)) + 112
    x0 = 540 - w // 2
    color = palette["start"]
    _layer(img, lambda d: d.rounded_rectangle(
        _box((x0, y - 34, x0 + w, y + 34)), 34 * S,
        fill=(*_mix(theme.bg_mid, color, 0.20), 225), outline=(*color, 230), width=2 * S))
    draw = ImageDraw.Draw(img)
    # icon differs by shape, so the state does not rely on color alone
    ix, iy, ink = x0 + w - 44, y, (*color,)
    if key == "active":
        draw.line([(p * S, q * S) for p, q in ((ix - 13, iy), (ix - 4, iy + 9), (ix + 13, iy - 10))],
                  fill=ink, width=6 * S, joint="curve")
    elif key == "warning":
        draw.polygon([(p * S, q * S) for p, q in ((ix, iy - 16), (ix + 17, iy + 13), (ix - 17, iy + 13))], fill=ink)
        draw.rectangle(_box((ix - 2, iy - 7, ix + 2, iy + 3)), fill=theme.bg_mid)
        draw.ellipse(_box((ix - 3, iy + 6, ix + 3, iy + 11)), fill=theme.bg_mid)
    elif key == "disabled":
        for dx in (-9, 4):
            draw.rounded_rectangle(_box((ix + dx, iy - 13, ix + dx + 6, iy + 13)), 2 * S, fill=ink)
    else:
        for a, b in (((-11, -11), (11, 11)), ((-11, 11), (11, -11))):
            draw.line([((ix + a[0]) * S, (iy + a[1]) * S), ((ix + b[0]) * S, (iy + b[1]) * S)],
                      fill=ink, width=6 * S)
    _text(draw, x0 + (w - 56) / 2 + 6, y - 2, label, font, theme.text_main)


def render_usage_card(data: UsageCardData | dict, theme: CardTheme | dict | None = None,
                      settings: CardSettings | dict | None = None) -> io.BytesIO:
    data = _coerce(UsageCardData, data)
    theme = _coerce(CardTheme, theme)
    settings = _coerce(CardSettings, settings)
    lang = "en" if settings.language.lower() == "en" else "fa"
    rtl = lang == "fa"
    text = _LABELS[lang]
    digits = settings.digits

    total = max(0.0, float(data.total_bytes or 0))
    used = max(0.0, float(data.used_bytes or 0))
    unlimited = total <= 0
    remaining = None if unlimited else max(0.0, total - used)
    ratio = None if unlimited else remaining / total
    days_label, date_label, is_expired = format_expiry_info(
        data.expiry_ms, data.now_ms, settings.calendar, digits, settings.tz_name, lang
    )

    status = str(data.status or "active").lower()
    days_val = None
    if not is_expired and days_label and days_label not in ("نامحدود", "Unlimited", "∞"):
        ascii_num = days_label.translate(_EN_DIGITS).split()[0]
        try:
            days_val = int(ascii_num)
        except ValueError:
            days_val = None

    if status in ("disabled", "inactive", "suspended"):
        state = "disabled"
    elif status == "expired" or is_expired:
        state = "expired"
    elif status == "limited" or (not unlimited and remaining <= 0):
        state = "limited"
    elif (ratio is not None and ratio <= 0.20) or (days_val is not None and 0 < days_val <= 3):
        state = "warning"
    else:
        state = "active"
    palette = choose_palette(ratio, state, theme, settings.accent_color)
    accent = palette["start"]

    notice = " ".join(str(settings.notice_text or "").split())
    height = HEIGHT if notice else HEIGHT_NO_NOTICE
    img = _background(theme, height, palette)
    draw = ImageDraw.Draw(img)

    _header(img, draw, theme, settings, rtl)

    raw_name = _strip_unrenderable_emoji(data.username or data.service_name or "") or "کاربر"
    name = truncate_text(raw_name, 48)
    greeting = f"{text['hello']} {name}".strip()
    font, greeting = _fit_font(greeting, 920, 48, 30, True)
    _text(ImageDraw.Draw(img), 540, 204, greeting, font, theme.text_main)
    _status_pill(img, 278, text[palette["status_key"]], palette, theme)

    _glass(img, (56, 340, 1024, 1236), 48, theme)

    # hero gauge
    gauge_ratio = 1.0 if unlimited else ratio
    if state == "limited":
        gauge_ratio = 0.0
    cx, cy = 540, 666
    _gauge(img, cx, cy, gauge_ratio, palette)
    draw = ImageDraw.Draw(img)
    if unlimited:
        value, caption = text["unlimited"], text["quota"]
    else:
        rem_val = 0.0 if (remaining is None or state == "limited") else remaining
        value, unit = format_volume_value_unit(rem_val, digits, lang)
        caption = text["left"].format(unit)
    font, value = _fit_font(value, 310, 92 if unlimited else 150, 56, True)
    _text(draw, cx, cy - 26, value, font, theme.text_main)
    font, caption = _fit_font(caption, 300, 40, 28)
    _text(draw, cx, cy + 82, caption, font, theme.text_muted)

    # supporting stats
    _layer(img, lambda d: [d.line(_box(line), fill=(160, 210, 255, 90), width=2 * S) for line in
                           ((96, 996, 984, 996), (384, 1028, 384, 1200), (696, 1028, 696, 1200))])
    draw = ImageDraw.Draw(img)
    columns = (840, 540, 228) if rtl else (228, 540, 840)
    total_text = text["unlimited"] if unlimited else format_volume_compact(total, digits, lang)
    time_color = accent if state == "expired" or (days_val is not None and 0 < days_val <= 3) else theme.text_main
    stats = (
        (text["used"], format_volume_compact(used, digits, lang), "", theme.text_main),
        (text["total"], total_text, "", theme.text_main),
        (text["time"], days_label, date_label, time_color),
    )
    for x, (label, value, sub, color) in zip(columns, stats):
        _text(draw, x, 1046, label, _font(34), theme.text_muted)
        font, value = _fit_font(value, 270, 48, 30, True)
        _text(draw, x, 1118, value, font, color)
        if sub:
            _text(draw, x, 1184, sub, _font(32), theme.text_muted)

    if notice:
        _glass(img, (56, 1262, 1024, 1358), 30, theme)
        draw = ImageDraw.Draw(img)
        font, notice = _fit_font(notice, 830, 36, 26)
        half = _width(notice, font) / 2
        center = 516 if rtl else 564  # text and info icon are centered as one group
        ix = center + (half + 36 if rtl else -half - 36)
        _text(draw, center, 1308, notice, font, theme.text_main)
        draw.ellipse(_box((ix - 17, 1293, ix + 17, 1327)), outline=accent, width=4 * S)
        draw.rectangle(_box((ix - 2, 1307, ix + 2, 1319)), fill=accent)
        draw.ellipse(_box((ix - 3, 1298, ix + 3, 1304)), fill=accent)

    header_empty = not (settings.show_logo or settings.brand_name.strip()
                        or (settings.show_lang_chip and settings.lang_code.strip()))
    if header_empty:  # trim the unused header band
        img = img.crop((0, 90 * S, WIDTH * S, height * S))
        height -= 90
    img = img.resize((WIDTH, height), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=6)
    fmt = "png"
    if buf.tell() > MAX_PNG_BYTES:
        for quality in (92, 85, 75):
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=quality, optimize=True, subsampling=0)
            fmt = "jpeg"
            if buf.tell() <= MAX_PNG_BYTES:
                break
    buf.seek(0)
    return buf


# ---------------------------------------------------------------- cache, async, files

_CARD_CACHE: OrderedDict[str, tuple[float, bytes, str]] = OrderedDict()
_CARD_CACHE_LOCK = threading.Lock()


def _logo_signature(logo_path: str | None) -> tuple[str, int]:
    if not logo_path:
        return ("", 0)
    p = Path(logo_path)
    try:
        if p.is_file():
            return (str(p.resolve()), p.stat().st_mtime_ns)
    except OSError:
        pass
    return (str(p), 0)


def card_cache_key(
    data: UsageCardData | dict,
    settings: CardSettings | CardTheme | dict | None = None,
    settings_version: str = "1",
    *,
    theme: CardTheme | dict | None = None,
) -> str:
    if isinstance(settings, CardTheme):
        theme, settings = settings, None
    d = _coerce(UsageCardData, data)
    t = _coerce(CardTheme, theme)
    s = _coerce(CardSettings, settings)
    used_mb = int(d.used_bytes // (1024 * 1024))
    min_bucket = int((d.now_ms or time.time() * 1000) // 60_000)
    logo_file = _logo_file(s) if s.show_logo else None
    logo_sig = _logo_signature(str(logo_file) if logo_file else None)
    payload = {
        "id": str(d.config_id),
        "u": d.username,
        "used_mb": used_mb,
        "total": int(d.total_bytes),
        "exp": int(d.expiry_ms),
        "st": d.status,
        "svc": d.service_name,
        "m": min_bucket,
        "t": asdict(t),
        "s": [
            s.enabled,
            s.notice_text,
            s.show_logo,
            s.show_lang_chip,
            s.lang_code,
            s.digits,
            s.calendar,
            s.brand_name,
            s.accent_color,
            s.language,
            logo_sig,
        ],
        "v": str(settings_version),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def render_usage_card_cached(
    data: UsageCardData | dict,
    theme: CardTheme | dict | None = None,
    settings: CardSettings | dict | None = None,
    *,
    settings_version: str = "1",
    ttl_seconds: float = CACHE_TTL,
    force_refresh: bool = False,
) -> tuple[bytes, str, str]:
    """Return (image_bytes, fmt, cache_key) with thread-safe LRU + TTL caching."""
    key = card_cache_key(data, settings, settings_version=settings_version, theme=theme)
    now = time.monotonic()
    if not force_refresh and ttl_seconds > 0:
        with _CARD_CACHE_LOCK:
            hit = _CARD_CACHE.get(key)
            if hit and now < hit[0]:
                _CARD_CACHE.move_to_end(key)
                return hit[1], hit[2], key
    buf = render_usage_card(data, theme, settings)
    blob = buf.getvalue()
    fmt = "jpeg" if blob.startswith(b"\xff\xd8") else "png"
    if ttl_seconds > 0:
        with _CARD_CACHE_LOCK:
            _CARD_CACHE[key] = (now + ttl_seconds, blob, fmt)
            _CARD_CACHE.move_to_end(key)
            while len(_CARD_CACHE) > CACHE_MAX:
                _CARD_CACHE.popitem(last=False)
    return blob, fmt, key


def clear_usage_card_cache() -> None:
    with _CARD_CACHE_LOCK:
        _CARD_CACHE.clear()


async def render_usage_card_async(
    data: UsageCardData | dict,
    theme: CardTheme | dict | None = None,
    settings: CardSettings | dict | None = None,
    *,
    settings_version: str = "1",
    ttl_seconds: float = CACHE_TTL,
    force_refresh: bool = False,
) -> tuple[bytes, str, str]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None,
        lambda: render_usage_card_cached(
            data,
            theme,
            settings,
            settings_version=settings_version,
            ttl_seconds=ttl_seconds,
            force_refresh=force_refresh,
        ),
    )


def card_filename(config_id: int | str, fmt: str = "png") -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(config_id)).strip("_")[:64] or "card"
    ext = "jpg" if str(fmt).lower().lstrip(".") in ("jpg", "jpeg") else "png"
    return f"usage_{safe}.{ext}"


def generate_qr_png(url: str) -> io.BytesIO:
    import qrcode
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buf, "PNG")
    buf.seek(0)
    return buf


async def generate_qr_png_async(url: str) -> bytes:
    loop = asyncio.get_running_loop()
    return (await loop.run_in_executor(None, generate_qr_png, url)).getvalue()


if __name__ == "__main__":
    out_dir = Path("/tmp/usage_card_previews")
    out_dir.mkdir(parents=True, exist_ok=True)
    now = 1_796_000_000_000
    day = 86_400_000
    base = dict(config_id=1, username="sara_aqua", used_bytes=5.2 * GB, total_bytes=50 * GB,
                expiry_ms=now + 45 * day, now_ms=now)
    brand = {"brand_name": "AQUA VPN"}
    samples = {
        "healthy": ({}, brand),
        "near_limit": ({"used_bytes": 44 * GB, "expiry_ms": now + 2 * day}, brand),
        "exceeded": ({"used_bytes": 53 * GB}, brand),
        "expired": ({"expiry_ms": now - day}, brand),
        "disabled": ({"status": "disabled"}, brand),
        "unlimited": ({"total_bytes": 0, "expiry_ms": 0}, brand),
        "notice_off": ({}, {**brand, "notice_text": "", "show_logo": False, "brand_name": ""}),
        "long_names": ({"username": "کاربر_بسیار_طولانی_sara_aqua_premium_2026_family"},
                       {"brand_name": "سرویس اختصاصی پرسرعت آلفا پلاس ۲۰۲۶ Premium", "show_lang_chip": True}),
        "english": ({"total_bytes": 2.5 * 1024 * GB},
                    {**brand, "language": "en", "digits": "en", "calendar": "gregorian",
                     "notice_text": "Updated daily", "accent_color": "#8B5CF6", "show_lang_chip": True,
                     "lang_code": "EN"}),
    }
    for name, (data_over, settings_over) in samples.items():
        started = time.perf_counter()
        blob, fmt, _ = render_usage_card_cached({**base, **data_over}, settings=settings_over)
        ext = "png" if fmt == "png" else "jpg"
        (out_dir / f"{name}.{ext}").write_bytes(blob)
        print(f"{name}: {time.perf_counter() - started:.2f}s, {len(blob) / 1000:.0f} KB, {ext}")
