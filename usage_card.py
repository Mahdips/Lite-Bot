"""Feature 3: High-DPI glassmorphic subscription usage card renderer.

Pure functional core:
    render_usage_card(data, theme=None, settings=None) -> BytesIO

Matches the dark navy/teal glassmorphic web dashboard aesthetic with:
- Deep navy->teal gradient + radial accent glow + subtle vignette/grain
- Header with vector-rasterized brand logo + optional language chip
- RTL Persian greeting ("سلام <username>") + colored status pill
- Optional translucent notice banner with vector refresh icon
- Frosted glass main card with glowing gradient liquid-wave ring gauge,
  bubbles, frosted center disc, automatic GB/MB/TB unit switching, and
  3-column stats box (مصرف‌شده / حجم کل / اعتبار + Jalali date)
- 2x supersampled rendering downscaled with LANCZOS for crisp typography
- Short-TTL hash cache + async executor wrapper + QR code generator
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import os
import random
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import arabic_reshaper
import jdatetime
import qrcode
from bidi.algorithm import get_display
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, features

from texts import t as tr

BASE_DIR = Path(__file__).resolve().parent
FONTS_DIR = BASE_DIR / "fonts"
FONT_REGULAR_PATH = FONTS_DIR / "Vazirmatn-Regular.ttf"
FONT_BOLD_PATH = FONTS_DIR / "Vazirmatn-Bold.ttf"
DEFAULT_LOGO_SVG_PATH = BASE_DIR / "logo.svg"

TEHRAN_TZ = ZoneInfo("Asia/Tehran")
TELEGRAM_COPY_TEXT_LIMIT = 256
MAX_PNG_BYTES = 1_000_000  # ~1 MB threshold before JPEG fallback

# Logical output size (portrait ~9:15, Telegram-friendly)
FINAL_W = 1080
FINAL_H = 1780
RENDER_SCALE = 2

_FA_DIGITS = str.maketrans("0123456789.,", "۰۱۲۳۴۵۶۷۸۹٫٬")
_EN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٫٬", "0123456789.,")


# ── Settings & Data Models ───────────────────────────────────────────────────


@dataclass
class CardSettings:
    enabled: bool = True
    notice_text: str = "روزانه آپدیت می‌شود"
    show_logo: bool = True
    show_lang_chip: bool = False
    lang_code: str = "FA"
    digits: str = "fa"  # "fa" or "en"
    calendar: str = "jalali"  # "jalali" or "gregorian"
    brand_name: str = ""
    brand_is_explicit: bool = False
    accent_color: str = ""  # optional "#RRGGBB" override
    logo_path: str | None = None
    tz_name: str = "Asia/Tehran"


@dataclass
class CardTheme:
    bg_top: tuple[int, int, int] = (11, 31, 45)
    bg_mid: tuple[int, int, int] = (10, 25, 41)
    bg_bot: tuple[int, int, int] = (7, 19, 31)
    cyan_start: tuple[int, int, int] = (56, 232, 255)
    cyan_end: tuple[int, int, int] = (37, 150, 255)
    cyan_glow: tuple[int, int, int] = (28, 184, 232)
    warn_start: tuple[int, int, int] = (251, 191, 36)
    warn_end: tuple[int, int, int] = (249, 115, 22)
    warn_glow: tuple[int, int, int] = (245, 158, 11)
    danger_start: tuple[int, int, int] = (251, 113, 133)
    danger_end: tuple[int, int, int] = (239, 68, 68)
    danger_glow: tuple[int, int, int] = (239, 68, 68)


@dataclass
class UsageCardData:
    config_id: int | str
    username: str
    used_bytes: float = 0.0
    total_bytes: float = 0.0  # 0 means unlimited
    expiry_ms: int = 0  # 0 means unlimited
    status: str = "active"  # "active", "expired", "limited", "disabled"
    service_name: str = ""
    now_ms: int | None = None


# ── Formatting & RTL Helpers ─────────────────────────────────────────────────


def to_persian_digits(text: str, enabled: bool = True) -> str:
    if not enabled:
        return text
    return str(text).translate(_FA_DIGITS)


def format_decimal(value: float, digits: str = "fa") -> str:
    """Format a number cleanly: drop trailing .0, show 1 decimal for <10 GB or MB."""
    v = max(0.0, float(value))
    if v >= 100:
        s = f"{v:,.0f}"
    elif v >= 10:
        s = f"{v:.1f}".rstrip("0").rstrip(".")
    elif v >= 1:
        s = f"{v:.2f}".rstrip("0").rstrip(".")
        if "." in s and len(s.split(".")[1]) > 1:
            s = f"{v:.1f}"
    elif v == 0:
        s = "0"
    else:
        s = f"{v:.2f}".rstrip("0").rstrip(".")
    return to_persian_digits(s, enabled=(digits == "fa"))


def format_volume_value_unit(num_bytes: float, digits: str = "fa") -> tuple[str, str]:
    """Return (formatted_number, unit_label) automatically picking MB / GB / TB."""
    b = max(0.0, float(num_bytes))
    gb = b / (1024**3)
    if b == 0:
        return to_persian_digits("0", digits == "fa"), "گیگ"
    if gb >= 1024.0:
        tb = gb / 1024.0
        return format_decimal(tb, digits), "ترابایت"
    if gb >= 1.0:
        return format_decimal(gb, digits), "گیگ"
    mb = b / (1024**2)
    if mb < 1.0 and b > 0:
        return to_persian_digits("1", digits == "fa"), "مگ"
    return format_decimal(mb, digits), "مگ"


def format_volume_compact(num_bytes: float, digits: str = "fa") -> str:
    num, unit = format_volume_value_unit(num_bytes, digits)
    return f"{num} {unit}"


def format_expiry_info(
    expiry_ms: int,
    *,
    now_ms: int | None = None,
    calendar: str = "jalali",
    digits: str = "fa",
    tz_name: str = "Asia/Tehran",
) -> tuple[str, str, bool]:
    """Return (days_label, date_label, is_expired).

    expiry_ms == 0 (or negative 3x-ui on-hold sentinel like -86400000 when not expired)
    is treated carefully:
      - expiry_ms == 0 -> unlimited (∞, "")
      - negative values in 3x-ui represent days after first connection (-N * 86400000)
    """
    use_fa = digits == "fa"
    if expiry_ms == 0:
        return "∞", "", False

    # Handle 3x-ui negative duration (on-hold: -days * 86400000)
    if expiry_ms < 0:
        hold_days = max(1, int(round(abs(expiry_ms) / 86_400_000)))
        label = f"{to_persian_digits(str(hold_days), use_fa)} {tr('card_days_unit')}"
        return label, "", False

    now_ts = int(now_ms if now_ms is not None else time.time() * 1000)
    diff_sec = (expiry_ms - now_ts) / 1000.0
    tz = ZoneInfo(tz_name) if tz_name else TEHRAN_TZ
    try:
        dt = datetime.fromtimestamp(expiry_ms / 1000.0, tz=tz)
    except (OSError, OverflowError, ValueError):
        dt = datetime.fromtimestamp(expiry_ms / 1000.0)

    if calendar == "gregorian":
        date_str = dt.strftime("%Y/%m/%d")
    else:
        jdt = jdatetime.datetime.fromgregorian(datetime=dt)
        date_str = f"{jdt.year:04d}/{jdt.month:02d}/{jdt.day:02d}"
    date_str = to_persian_digits(date_str, use_fa)

    if diff_sec <= 0:
        return tr("card_expired_label"), date_str, True

    days_left = int(math.ceil(diff_sec / 86_400.0))
    if days_left <= 0:
        return tr("card_less_than_day"), date_str, False
    return f"{to_persian_digits(str(days_left), use_fa)} {tr('card_days_unit')}", date_str, False


def _has_arabic_or_persian(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if 0x0600 <= code <= 0x06FF or 0x0750 <= code <= 0x077F or 0xFB50 <= code <= 0xFDFF or 0xFE70 <= code <= 0xFEFF:
            return True
    return False


# Code points that never change BiDi ordering (digits, decimal/thousands
# separators, arithmetic signs, Tatweel and ZWNJ). A string made only of these
# is a plain number or date and must keep left-to-right glyph order.
_NON_LETTER_ARABIC = frozenset(
    {0x066A, 0x066B, 0x066C, 0x066D, 0x06DD, 0x06E9, 0x06EE, 0x06EF, 0x200C}
    | set(range(0x0660, 0x066A))  # Arabic-Indic digits ٠-٩
    | set(range(0x06F0, 0x06FA))  # Persian digits ۰-۹
)


def _needs_rtl_direction(text: str) -> bool:
    """True only when ``text`` contains Arabic/Persian *letters*.

    Persian digits and ``٫`` sit inside the Arabic block too, so a pure number
    such as ``۳۷٫۵`` or a date like ``۱۴۰۴/۱۰/۱۲`` must not be forced RTL: that
    would mirror the digit order and misplace the separators.
    """
    for ch in text:
        code = ord(ch)
        if code in _NON_LETTER_ARABIC:
            continue
        if 0x0600 <= code <= 0x06FF or 0x0750 <= code <= 0x077F or 0xFB50 <= code <= 0xFDFF or 0xFE70 <= code <= 0xFEFF:
            return True
    return False


# Pillow is built with libraqm (HarfBuzz + FriBiDi) in every target environment,
# so it shapes Arabic script and reorders BiDi itself when direction="rtl" is
# passed. Pre-shaping with arabic_reshaper/python-bidi on top of that applies
# shaping and reordering twice, which breaks glyph joining and produces the
# overlapping, scrambled letters seen on the cards.
_HAS_RAQM = features.check("raqm")


def _text_kwargs(text: str) -> dict[str, Any]:
    """Keyword arguments that make Pillow shape/bi-di ``text`` correctly."""
    if _HAS_RAQM and _needs_rtl_direction(text):
        return {"direction": "rtl", "language": "fa"}
    return {}


def _strip_unrenderable_emoji(text: str) -> str:
    """Keep Latin, Persian/Arabic, digits, punctuation; replace common emoji with safe text or strip unsupported glyphs."""
    # Vazirmatn supports Latin, Arabic/Persian, digits, and standard symbols, not color emoji.
    # Strip high-plane emoji (U+1F000+) and variation selectors/ZWJ so no tofu boxes render.
    out = []
    for ch in text:
        cp = ord(ch)
        if cp >= 0x1F000 or cp in (0xFE0F, 0x200D, 0x20E3):
            continue
        if 0x2600 <= cp <= 0x27BF:
            continue
        out.append(ch)
    cleaned = " ".join("".join(out).split())
    return cleaned or "کاربر"


def shape_rtl(text: str) -> str:
    """Return text ready for Pillow to shape as RTL.

    With libraqm, the logical (unshaped) string is returned unchanged and the
    caller passes the result of :func:`_text_kwargs` to ``draw.text``. Only on a
    Pillow without Raqm do we fall back to manual reshaping and reordering.
    """
    if not text:
        return ""
    clean = _strip_unrenderable_emoji(str(text))
    if not _HAS_RAQM and _has_arabic_or_persian(clean):
        reshaped = arabic_reshaper.reshape(clean)
        return get_display(reshaped)
    return clean


def truncate_text(text: str, max_chars: int = 24) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _parse_hex_rgb(hex_str: str) -> tuple[int, int, int] | None:
    s = (hex_str or "").strip().lstrip("#")
    if len(s) != 6:
        return None
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return None


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = FONT_BOLD_PATH if bold else FONT_REGULAR_PATH
    if path.exists():
        return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


# ── Color Logic ──────────────────────────────────────────────────────────────


def choose_palette(
    remaining_ratio: float | None,
    status: str,
    theme: CardTheme,
    accent_override: str = "",
) -> dict[str, Any]:
    """Choose arc gradient, glow, and status badge colors based on remaining ratio & status."""
    override_rgb = _parse_hex_rgb(accent_override)
    st = (status or "active").lower()

    if override_rgb is not None and st == "active":
        r, g, b = override_rgb
        c_start = (min(255, r + 45), min(255, g + 45), min(255, b + 45))
        c_end = (max(0, r - 25), max(0, g - 25), min(255, b + 15))
        return {
            "mode": "custom",
            "arc_start": c_start,
            "arc_end": c_end,
            "glow": override_rgb,
            "status_color": (34, 197, 94),
            "status_key": "card_status_active",
        }

    if st == "disabled":
        return {
            "mode": "disabled",
            "arc_start": (148, 163, 184),
            "arc_end": (100, 116, 139),
            "glow": (148, 163, 184),
            "status_color": (148, 163, 184),
            "status_key": "card_status_disabled",
        }
    if st == "expired":
        return {
            "mode": "danger",
            "arc_start": theme.danger_start,
            "arc_end": theme.danger_end,
            "danger_end": theme.danger_end,
            "glow": theme.danger_glow,
            "status_color": (239, 68, 68),
            "status_key": "card_status_expired",
        }
    if st == "limited":
        return {
            "mode": "danger",
            "arc_start": theme.danger_start,
            "arc_end": theme.danger_end,
            "danger_end": theme.danger_end,
            "glow": theme.danger_glow,
            "status_color": (245, 158, 11),
            "status_key": "card_status_limited",
        }

    # Active: color logic by remaining ratio
    if remaining_ratio is None:
        # Unlimited volume
        return {
            "mode": "cyan",
            "arc_start": theme.cyan_start,
            "arc_end": theme.cyan_end,
            "danger_end": theme.danger_end,
            "glow": theme.cyan_glow,
            "status_color": (34, 197, 94),
            "status_key": "card_status_active",
        }
    if remaining_ratio <= 0.15:
        return {
            "mode": "danger",
            "arc_start": theme.danger_start,
            "arc_end": theme.danger_end,
            "danger_end": theme.danger_end,
            "glow": theme.danger_glow,
            "status_color": (34, 197, 94),
            "status_key": "card_status_active",
        }
    if remaining_ratio <= 0.40:
        return {
            "mode": "warn",
            "arc_start": theme.warn_start,
            "arc_end": theme.warn_end,
            "glow": theme.warn_glow,
            "status_color": (34, 197, 94),
            "status_key": "card_status_active",
        }
    return {
        "mode": "cyan",
        "arc_start": theme.cyan_start,
        "arc_end": theme.cyan_end,
        "glow": theme.cyan_glow,
        "status_color": (34, 197, 94),
        "status_key": "card_status_active",
    }


# ── Vector Brand Logo Rasterizer ─────────────────────────────────────────────


def _draw_brand_logo_image(size: int) -> Image.Image:
    """Draw the Lite Bot rounded-globe+checkmark logo (matching logo.svg) at high resolution."""
    hi = size * 2
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    # Create diagonal gradient (#7c9eff -> #3ddbc0)
    grad = Image.new("RGBA", (hi, hi))
    px = grad.load()
    c1 = (124, 158, 255)
    c2 = (61, 219, 192)
    for y in range(hi):
        for x in range(hi):
            t = (x + y) / (2.0 * max(1, hi - 1))
            px[x, y] = (
                int(c1[0] + (c2[0] - c1[0]) * t),
                int(c1[1] + (c2[1] - c1[1]) * t),
                int(c1[2] + (c2[2] - c1[2]) * t),
                255,
            )
    mask = Image.new("L", (hi, hi), 0)
    md = ImageDraw.Draw(mask)
    pad = int(hi * 0.04)
    md.rounded_rectangle([pad, pad, hi - pad, hi - pad], radius=int(hi * 0.25), fill=255)
    img.paste(grad, (0, 0), mask)

    d = ImageDraw.Draw(img)
    dark = (11, 16, 32, 235)
    cx, cy = hi // 2, hi // 2
    r = int(hi * 0.35)
    sw = max(3, int(hi * 0.065))
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=dark, width=sw)
    d.line([cx - r, cy, cx + r, cy], fill=dark, width=sw)
    d.line([cx, cy - r, cx, cy + r], fill=dark, width=sw)
    d.ellipse([cx - int(r * 0.44), cy - r, cx + int(r * 0.44), cy + r], outline=dark, width=sw)

    # White checkmark
    pts = [
        (int(hi * 0.35), int(hi * 0.50)),
        (int(hi * 0.45), int(hi * 0.60)),
        (int(hi * 0.66), int(hi * 0.39)),
    ]
    d.line(pts, fill=(255, 255, 255, 255), width=max(4, int(hi * 0.075)), joint="curve")
    for px_pt in pts:
        rr = max(2, int(hi * 0.037))
        d.ellipse([px_pt[0] - rr, px_pt[1] - rr, px_pt[0] + rr, px_pt[1] + rr], fill=(255, 255, 255, 255))

    return img.resize((size, size), Image.Resampling.LANCZOS)


def _load_logo(size: int, logo_path: str | None = None) -> Image.Image:
    if logo_path and Path(logo_path).exists():
        try:
            raw = Image.open(logo_path).convert("RGBA")
            raw.thumbnail((size, size), Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            ox = (size - raw.width) // 2
            oy = (size - raw.height) // 2
            canvas.alpha_composite(raw, (ox, oy))
            return canvas
        except Exception:
            pass
    return _draw_brand_logo_image(size)


# ── Drawing Primitives ───────────────────────────────────────────────────────


def _draw_vertical_gradient(
    w: int,
    h: int,
    top: tuple[int, int, int],
    mid: tuple[int, int, int],
    bot: tuple[int, int, int],
) -> Image.Image:
    """Fast vertical 3-stop gradient using 1px strip resize."""
    strip = Image.new("RGB", (1, h))
    px = strip.load()
    for y in range(h):
        t = y / max(1, h - 1)
        if t < 0.5:
            u = t * 2.0
            c = tuple(int(top[i] + (mid[i] - top[i]) * u) for i in range(3))
        else:
            u = (t - 0.5) * 2.0
            c = tuple(int(mid[i] + (bot[i] - mid[i]) * u) for i in range(3))
        px[0, y] = c
    return strip.resize((w, h), Image.Resampling.BILINEAR).convert("RGBA")


def _add_radial_glow(canvas: Image.Image, cx: int, cy: int, radius: int, color: tuple[int, int, int], alpha: int) -> None:
    """Add a smooth radial glow onto canvas (fast downscaled blur)."""
    scale = 4
    gw = max(16, (radius * 2) // scale)
    gh = max(16, (radius * 2) // scale)
    glow = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
    d = ImageDraw.Draw(glow)
    center = gw // 2
    steps = 18
    for i in range(steps, 0, -1):
        frac = i / steps
        r = max(1, int(center * frac))
        a = int(alpha * ((1.0 - frac) ** 1.6) * 0.45)
        if a > 0:
            d.ellipse([center - r, center - r, center + r, center + r], fill=(*color, a))
    glow = glow.resize((radius * 2, radius * 2), Image.Resampling.BILINEAR)
    canvas.alpha_composite(glow, (cx - radius, cy - radius))


def _draw_glass_panel(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
    *,
    fill_alpha: int = 18,
    border_alpha: int = 44,
    blur_radius: int = 24,
    shadow_alpha: int = 95,
) -> None:
    """Frosted glassmorphism panel: drop shadow + blurred background crop + translucent fill + light border."""
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1

    # 1. Soft drop shadow
    sh_pad = 36
    sh = Image.new("RGBA", (w + sh_pad * 2, h + sh_pad * 2), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.rounded_rectangle([sh_pad, sh_pad + 12, w + sh_pad, h + sh_pad + 12], radius=radius, fill=(0, 4, 10, shadow_alpha))
    sh = sh.filter(ImageFilter.GaussianBlur(18))
    canvas.alpha_composite(sh, (x1 - sh_pad, y1 - sh_pad))

    # 2. Frosted backdrop crop (downscale -> blur -> upscale: visually identical, ~4x faster)
    crop_raw = canvas.crop((x1, y1, x2, y2))
    bw, bh = max(16, w // 2), max(16, h // 2)
    crop = crop_raw.resize((bw, bh), Image.Resampling.BILINEAR).filter(
        ImageFilter.GaussianBlur(max(1, blur_radius // 2))
    ).resize((w, h), Image.Resampling.BILINEAR)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    glass = Image.new("RGBA", (w, h), (255, 255, 255, fill_alpha))
    crop = Image.alpha_composite(crop, glass)
    canvas.paste(crop, (x1, y1), mask)

    # 3. Subtle top specular sheen + crisp border
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rounded_rectangle([x1, y1, x2 - 1, y2 - 1], radius=radius, outline=(255, 255, 255, border_alpha), width=2)
    canvas.alpha_composite(overlay)


def _build_ring_mask(size: int, radius: float, stroke: int, start_deg: float, sweep_deg: float) -> Image.Image:
    """Create a supersampled arc mask with smooth rounded endcaps."""
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    cx = cy = size / 2.0
    bbox = [cx - radius, cy - radius, cx + radius, cy + radius]
    if sweep_deg >= 359.9:
        d.ellipse(bbox, outline=255, width=stroke)
        return mask
    if sweep_deg <= 0.5:
        return mask

    end_deg = start_deg + sweep_deg
    d.arc(bbox, start=start_deg, end=end_deg, fill=255, width=stroke)

    # Round caps at both ends of the arc
    cap_r = stroke / 2.0
    for deg in (start_deg, end_deg):
        rad = math.radians(deg)
        px = cx + radius * math.cos(rad)
        py = cy + radius * math.sin(rad)
        d.ellipse([px - cap_r, py - cap_r, px + cap_r, py + cap_r], fill=255)
    return mask


def _make_gradient_rgba(size: int, c_start: tuple[int, int, int], c_end: tuple[int, int, int]) -> Image.Image:
    """Diagonal smooth gradient across the ring bounding box."""
    small = 128
    grad = Image.new("RGBA", (small, small))
    px = grad.load()
    for y in range(small):
        for x in range(small):
            t = (x * 0.65 + y * 0.35) / max(1, small - 1)
            px[x, y] = (
                int(c_start[0] + (c_end[0] - c_start[0]) * t),
                int(c_start[1] + (c_end[1] - c_start[1]) * t),
                int(c_start[2] + (c_end[2] - c_start[2]) * t),
                255,
            )
    return grad.resize((size, size), Image.Resampling.BILINEAR)


def _draw_liquid_ring_gauge(
    canvas: Image.Image,
    cx: int,
    cy: int,
    radius: int,
    stroke: int,
    ratio: float | None,
    c_start: tuple[int, int, int],
    c_end: tuple[int, int, int],
    glow_color: tuple[int, int, int],
) -> None:
    """Draw the glowing gradient liquid ring gauge with sine-wave stripes & bubbles."""
    size = int((radius + stroke) * 2 + 40)
    half = size // 2
    ox, oy = cx - half, cy - half

    # 1. Background grey track circle
    track = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    td = ImageDraw.Draw(track)
    track_w = max(14, int(stroke * 0.62))
    td.ellipse(
        [half - radius, half - radius, half + radius, half + radius],
        outline=(255, 255, 255, 34),
        width=track_w,
    )
    canvas.alpha_composite(track, (ox, oy))

    # Compute sweep
    if ratio is None:
        sweep = 360.0
    else:
        r_clamped = max(0.0, min(1.0, float(ratio)))
        sweep = 360.0 * r_clamped

    start_deg = -90.0

    # If depleted/expired (sweep <= 0.5), draw subtle faint red danger halo around track
    if sweep <= 0.5:
        faint_mask = _build_ring_mask(size, radius, max(10, int(stroke * 0.48)), 0.0, 360.0)
        faint = Image.new("RGBA", (size, size), (*glow_color, 65))
        empty = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        empty.paste(faint, (0, 0), faint_mask)
        canvas.alpha_composite(empty, (ox, oy))
    else:
        arc_mask = _build_ring_mask(size, radius, stroke, start_deg, sweep)

        # 2. Outer glow (downscaled GaussianBlur for speed & smoothness)
        glow_layer = Image.new("RGBA", (size, size), (*glow_color, 150))
        glow_masked = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        glow_masked.paste(glow_layer, (0, 0), arc_mask)
        glow_small = glow_masked.resize((size // 3, size // 3), Image.Resampling.BILINEAR)
        glow_blurred = glow_small.filter(ImageFilter.GaussianBlur(14)).resize((size, size), Image.Resampling.BILINEAR)
        canvas.alpha_composite(glow_blurred, (ox, oy))

        # 3. Gradient arc fill
        grad_img = _make_gradient_rgba(size, c_start, c_end)
        arc_rgba = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        arc_rgba.paste(grad_img, (0, 0), arc_mask)

        # 4. Subtle liquid sine-wave stripes clipped to the arc mask
        wave = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        wd = ImageDraw.Draw(wave)
        for offset_y, alpha_w, width_w in [(-0.28, 52, 16), (0.04, 42, 12), (0.36, 36, 18)]:
            pts = []
            steps = 48
            for i in range(steps + 1):
                t = i / steps
                wx = int(t * size)
                wy = int(
                    size * (0.5 + offset_y)
                    + math.sin(t * math.pi * 2.4 + offset_y * 5.0) * (size * 0.045)
                    + (t - 0.5) * size * 0.16
                )
                pts.append((wx, wy))
            wd.line(pts, fill=(255, 255, 255, alpha_w), width=width_w, joint="curve")
        wave_masked = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        wave_masked.paste(wave, (0, 0), arc_mask)
        arc_rgba = Image.alpha_composite(arc_rgba, wave_masked)

        # 5. 4 tiny luminous bubble dots clipped inside the arc
        bubbles = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        bd = ImageDraw.Draw(bubbles)
        if sweep > 25:
            for frac, dr_frac, b_rad, b_alpha in [
                (0.18, -0.18, 6, 145),
                (0.42, 0.22, 4, 130),
                (0.66, -0.20, 7, 155),
                (0.84, 0.16, 5, 135),
            ]:
                ang = math.radians(start_deg + sweep * frac)
                bx = half + (radius + stroke * dr_frac) * math.cos(ang)
                by = half + (radius + stroke * dr_frac) * math.sin(ang)
                bd.ellipse([bx - b_rad, by - b_rad, bx + b_rad, by + b_rad], fill=(255, 255, 255, b_alpha))
            bubbles_masked = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            bubbles_masked.paste(bubbles, (0, 0), arc_mask)
            arc_rgba = Image.alpha_composite(arc_rgba, bubbles_masked)

        canvas.alpha_composite(arc_rgba, (ox, oy))

    # 6. Inner frosted dark glass disc
    inner_r = int(radius - stroke * 0.85)
    disc_size = inner_r * 2 + 24
    disc = Image.new("RGBA", (disc_size, disc_size), (0, 0, 0, 0))
    dd = ImageDraw.Draw(disc)
    c = disc_size // 2
    dd.ellipse([c - inner_r, c - inner_r, c + inner_r, c + inner_r], fill=(10, 26, 40, 175))
    dd.ellipse([c - inner_r + 8, c - inner_r + 8, c + inner_r - 8, c + inner_r - 8], outline=(255, 255, 255, 36), width=2)
    canvas.alpha_composite(disc, (cx - c, cy - c))


def _text_bbox(draw: ImageDraw.ImageDraw, text: str, font) -> tuple[float, float, float, float]:
    return draw.textbbox((0, 0), text, font=font, **_text_kwargs(text))


def _fit_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: float,
    start_size: int,
    min_size: int,
    *,
    bold: bool = False,
    scale: int = RENDER_SCALE,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Shrink font size until rendered text fits within ``max_width``."""
    sz = start_size
    font = _load_font(sz * scale, bold=bold)
    while sz > min_size:
        bb = _text_bbox(draw, text, font)
        if (bb[2] - bb[0]) <= max_width:
            break
        sz -= 2
        font = _load_font(sz * scale, bold=bold)
    return font


def _draw_text_centered(draw: ImageDraw.ImageDraw, cx: float, cy: float, text: str, font, fill) -> None:
    bbox = _text_bbox(draw, text, font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((cx - tw / 2.0 - bbox[0], cy - th / 2.0 - bbox[1]), text, font=font, fill=fill, **_text_kwargs(text))


def _draw_text_right(draw: ImageDraw.ImageDraw, right_x: float, cy: float, text: str, font, fill) -> float:
    bbox = _text_bbox(draw, text, font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((right_x - tw - bbox[0], cy - th / 2.0 - bbox[1]), text, font=font, fill=fill, **_text_kwargs(text))
    return tw


def _draw_text_left(draw: ImageDraw.ImageDraw, left_x: float, cy: float, text: str, font, fill) -> float:
    bbox = _text_bbox(draw, text, font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((left_x - bbox[0], cy - th / 2.0 - bbox[1]), text, font=font, fill=fill, **_text_kwargs(text))
    return tw


def _add_subtle_vignette_and_grain(img: Image.Image) -> Image.Image:
    """Apply a soft edge vignette and subtle low-cost noise so dark gradients never band."""
    w, h = img.size
    # Low-res vignette upscaled
    vw, vh = 64, 96
    vig = Image.new("RGBA", (vw, vh), (0, 0, 0, 0))
    vpx = vig.load()
    for y in range(vh):
        ny = (y / (vh - 1)) * 2.0 - 1.0
        for x in range(vw):
            nx = (x / (vw - 1)) * 2.0 - 1.0
            dist = min(1.0, (nx * nx + ny * ny) ** 0.5)
            alpha = int(max(0.0, (dist - 0.65) / 0.35) ** 1.8 * 72)
            vpx[x, y] = (2, 8, 16, alpha)
    vig = vig.resize((w, h), Image.Resampling.BILINEAR)
    img = Image.alpha_composite(img, vig)

    # Subtle grain (tiled 128x128 seeded pattern — deterministic & ultra-fast)
    rng = random.Random(42)
    tile = Image.new("RGBA", (128, 128))
    tpx = tile.load()
    for y in range(128):
        for x in range(128):
            v = rng.randint(0, 255)
            tpx[x, y] = (v, v, v, 5)
    grain = Image.new("RGBA", (w, h))
    for y in range(0, h, 128):
        for x in range(0, w, 128):
            grain.paste(tile, (x, y))
    return Image.alpha_composite(img, grain)


# ── Main Pure Renderer ───────────────────────────────────────────────────────


def _coerce_data(data: UsageCardData | dict[str, Any]) -> UsageCardData:
    if isinstance(data, UsageCardData):
        return data
    return UsageCardData(
        config_id=data.get("config_id", 0),
        username=str(data.get("username") or "کاربر"),
        used_bytes=float(data.get("used_bytes") or 0.0),
        total_bytes=float(data.get("total_bytes") or 0.0),
        expiry_ms=int(data.get("expiry_ms") or 0),
        status=str(data.get("status") or "active"),
        service_name=str(data.get("service_name") or ""),
        now_ms=data.get("now_ms"),
    )


def _coerce_theme(theme: CardTheme | dict[str, Any] | None) -> CardTheme:
    if theme is None:
        return CardTheme()
    if isinstance(theme, CardTheme):
        return theme
    base = CardTheme()
    for k, v in theme.items():
        if hasattr(base, k):
            setattr(base, k, tuple(v) if isinstance(v, list) else v)
    return base


def _coerce_settings(settings: CardSettings | dict[str, Any] | None) -> CardSettings:
    if settings is None:
        return CardSettings()
    if isinstance(settings, CardSettings):
        return settings
    base = CardSettings()
    for k, v in settings.items():
        if hasattr(base, k):
            setattr(base, k, v)
    return base


def render_usage_card(
    data: UsageCardData | dict[str, Any],
    theme: CardTheme | dict[str, Any] | None = None,
    settings: CardSettings | dict[str, Any] | None = None,
) -> io.BytesIO:
    """Pure function: render a high-DPI glassmorphic usage card to a seeked BytesIO (PNG or JPEG)."""
    d = _coerce_data(data)
    th = _coerce_theme(theme)
    st = _coerce_settings(settings)
    use_fa = (st.digits or "fa").lower() != "en"
    calendar = (st.calendar or "jalali").lower()

    S = RENDER_SCALE
    W, H = FINAL_W * S, FINAL_H * S

    # Compute volume metrics & status normalization
    used_b = max(0.0, float(d.used_bytes))
    total_b = max(0.0, float(d.total_bytes))
    is_unlimited_volume = total_b <= 0.0
    remaining_b = 0.0 if is_unlimited_volume else max(0.0, total_b - used_b)
    if not is_unlimited_volume and remaining_b <= 0.0 and d.status == "active":
        eff_status = "limited"
    else:
        eff_status = (d.status or "active").lower()

    days_label, date_label, is_expired_time = format_expiry_info(
        d.expiry_ms,
        now_ms=d.now_ms,
        calendar=calendar,
        digits=st.digits,
        tz_name=st.tz_name,
    )
    if is_expired_time and eff_status == "active":
        eff_status = "expired"

    remaining_ratio: float | None = None if is_unlimited_volume else (
        0.0 if total_b <= 0 else max(0.0, min(1.0, remaining_b / total_b))
    )
    palette = choose_palette(remaining_ratio, eff_status, th, accent_override=st.accent_color)

    # 1. Background gradient + glow + vignette/grain
    canvas = _draw_vertical_gradient(W, H, th.bg_top, th.bg_mid, th.bg_bot)
    # Subtle top-right navy/teal atmospheric light
    _add_radial_glow(canvas, int(W * 0.85), int(H * 0.06), int(W * 0.45), (26, 98, 140), 85)
    # Ring glow behind gauge
    notice_visible = bool((st.notice_text or "").strip())
    card_y1 = (415 if notice_visible else 320) * S
    card_y2 = card_y1 + 905 * S
    ring_cy = card_y1 + 345 * S
    _add_radial_glow(canvas, W // 2, ring_cy, int(W * 0.48), palette["glow"], 115)
    canvas = _add_subtle_vignette_and_grain(canvas)

    draw = ImageDraw.Draw(canvas)
    margin = 72 * S

    # 2. Header Row: Brand Logo (right) + Optional Language Chip (left)
    header_cy = 96 * S
    brand_title = (st.brand_name or "").strip()
    if st.show_logo or brand_title:
        brand_right_x = W - margin
        if st.show_logo:
            logo_sz = 58 * S
            logo_im = _load_logo(logo_sz, st.logo_path)
            canvas.alpha_composite(logo_im, (W - margin - logo_sz, header_cy - logo_sz // 2))
            brand_right_x = W - margin - logo_sz - 20 * S
        if brand_title:
            brand_shaped = shape_rtl(truncate_text(brand_title, 26))
            brand_min_x = (margin + 180 * S) if st.show_lang_chip else (margin + 24 * S)
            brand_max_w = max(140 * S, brand_right_x - brand_min_x)
            f_brand = _fit_font(draw, brand_shaped, brand_max_w, 34, 20, bold=True, scale=S)
            _draw_text_right(
                draw,
                brand_right_x,
                header_cy,
                brand_shaped,
                f_brand,
                (235, 246, 255, 240),
            )

    if st.show_lang_chip:
        chip_txt = (st.lang_code or "FA").strip().upper()[:6]
        f_chip = _load_font(24 * S, bold=True)
        bbox = _text_bbox(draw, chip_txt, f_chip)
        cw = max(72 * S, (bbox[2] - bbox[0]) + 36 * S)
        ch = 46 * S
        chip_box = [margin, header_cy - ch // 2, margin + cw, header_cy + ch // 2]
        draw.rounded_rectangle(
            chip_box,
            radius=ch // 2,
            fill=(255, 255, 255, 18),
            outline=(255, 255, 255, 48),
            width=2,
        )
        _draw_text_centered(draw, margin + cw / 2.0, header_cy, chip_txt, f_chip, (210, 232, 245, 230))

    # 3. Greeting & Status Row
    greet_cy = (224 if notice_visible else 216) * S
    status_text = shape_rtl(tr(palette["status_key"]))
    f_status = _load_font(26 * S, bold=True)
    sb = _text_bbox(draw, status_text, f_status)
    st_w = (sb[2] - sb[0]) + 76 * S
    st_h = 56 * S
    sc = palette["status_color"]
    pill_box = [margin, greet_cy - st_h // 2, margin + st_w, greet_cy + st_h // 2]
    draw.rounded_rectangle(
        pill_box,
        radius=st_h // 2,
        fill=(*sc, 30),
        outline=(*sc, 155),
        width=2,
    )
    # Status dot
    dot_r = 8 * S
    dot_x = margin + 28 * S
    draw.ellipse([dot_x - dot_r, greet_cy - dot_r, dot_x + dot_r, greet_cy + dot_r], fill=(*sc, 255))
    _draw_text_left(draw, dot_x + 18 * S, greet_cy, status_text, f_status, (*sc, 255))

    # Greeting text on right ("سلام <username>")
    max_greet_px = (W - margin) - (pill_box[2] + 24 * S)
    raw_name = truncate_text((d.username or "کاربر").strip(), 28)
    greet_raw = tr("card_greeting", name=raw_name)
    greet_shaped = shape_rtl(greet_raw)
    f_greet = _fit_font(draw, greet_shaped, max_greet_px, 44, 24, bold=True, scale=S)
    _draw_text_right(draw, W - margin, greet_cy, greet_shaped, f_greet, (244, 250, 255, 255))

    # 4. Optional Notice Bar
    if notice_visible:
        ny1 = 290 * S
        ny2 = 368 * S
        _draw_glass_panel(
            canvas,
            (margin, ny1, W - margin, ny2),
            radius=24 * S,
            fill_alpha=18,
            border_alpha=38,
            blur_radius=14,
            shadow_alpha=45,
        )
        ndraw = ImageDraw.Draw(canvas)
        notice_cy = (ny1 + ny2) // 2
        # Vector circular refresh arrows icon on the right
        ic_cx = W - margin - 42 * S
        ic_r = 16 * S
        ic_col = palette["arc_start"]
        ndraw.arc(
            [ic_cx - ic_r, notice_cy - ic_r, ic_cx + ic_r, notice_cy + ic_r],
            start=35,
            end=315,
            fill=(*ic_col, 235),
            width=max(3, 4 * S),
        )
        # Arrowhead on arc
        ax = ic_cx + int(ic_r * math.cos(math.radians(35)))
        ay = notice_cy + int(ic_r * math.sin(math.radians(35)))
        ndraw.polygon(
            [(ax + 8 * S, ay + 2 * S), (ax - 6 * S, ay + 7 * S), (ax - 2 * S, ay - 9 * S)],
            fill=(*ic_col, 235),
        )
        notice_shaped = shape_rtl(truncate_text(st.notice_text.strip(), 48))
        notice_right_x = ic_cx - 28 * S
        notice_max_w = max(120 * S, notice_right_x - (margin + 24 * S))
        f_notice = _fit_font(draw, notice_shaped, notice_max_w, 28, 18, bold=False, scale=S)
        _draw_text_right(
            ndraw,
            notice_right_x,
            notice_cy,
            notice_shaped,
            f_notice,
            (215, 232, 244, 230),
        )

    # 5. Main Glassmorphic Card
    card_margin = 54 * S
    card_box = (card_margin, card_y1, W - card_margin, card_y2)
    _draw_glass_panel(
        canvas,
        card_box,
        radius=56 * S,
        fill_alpha=17,
        border_alpha=44,
        blur_radius=26,
        shadow_alpha=105,
    )

    # 5a. Ring Gauge inside upper card
    ring_cx = W // 2
    ring_r = 250 * S
    ring_stroke = 38 * S
    _draw_liquid_ring_gauge(
        canvas,
        ring_cx,
        ring_cy,
        ring_r,
        ring_stroke,
        remaining_ratio,
        palette["arc_start"],
        palette["arc_end"],
        palette["glow"],
    )

    # Center Disc Text (Big remaining digits + unit label)
    draw = ImageDraw.Draw(canvas)
    if is_unlimited_volume:
        big_val = "∞"
        big_unit = shape_rtl(tr("card_unlimited"))
        f_big = _load_font(150 * S, bold=True)
        f_unit = _load_font(34 * S, bold=False)
    elif remaining_b <= 0.0:
        big_val = to_persian_digits("0", use_fa)
        big_unit = shape_rtl(tr("card_remaining_unit_gb"))
        f_big = _load_font(128 * S, bold=True)
        f_unit = _load_font(34 * S, bold=False)
    else:
        gb_val = remaining_b / (1024**3)
        if gb_val >= 1024.0:
            big_val = format_decimal(gb_val / 1024.0, st.digits)
            big_unit = shape_rtl(tr("card_remaining_unit_tb"))
            f_big = _load_font(112 * S, bold=True)
        elif gb_val >= 1.0:
            big_val = format_decimal(gb_val, st.digits)
            big_unit = shape_rtl(tr("card_remaining_unit_gb"))
            f_big = _load_font(124 * S if len(big_val) <= 4 else 96 * S, bold=True)
        else:
            mb_val = max(1.0, remaining_b / (1024**2))
            big_val = format_decimal(mb_val, st.digits)
            big_unit = shape_rtl(tr("card_remaining_unit_mb"))
            f_big = _load_font(112 * S if len(big_val) <= 5 else 92 * S, bold=True)
        f_unit = _load_font(34 * S, bold=False)

    inner_r = int(ring_r - ring_stroke * 0.85)
    big_val_max_w = inner_r * 1.72
    big_val_start = 150 if is_unlimited_volume else (128 if remaining_b <= 0.0 else 124)
    f_big = _fit_font(draw, big_val, big_val_max_w, big_val_start, 72, bold=True, scale=S)
    _draw_text_centered(draw, ring_cx, ring_cy - 26 * S, big_val, f_big, (248, 252, 255, 255))
    big_unit_max_w = inner_r * 1.65
    f_unit = _fit_font(draw, big_unit, big_unit_max_w, 34, 24, bold=False, scale=S)
    _draw_text_centered(draw, ring_cx, ring_cy + 78 * S, big_unit, f_unit, (176, 206, 224, 225))

    # 5b. Stats Row (3-column translucent box inside lower card)
    stats_x1 = card_margin + 36 * S
    stats_x2 = W - card_margin - 36 * S
    stats_y1 = card_y2 - 265 * S
    stats_y2 = card_y2 - 44 * S
    _draw_glass_panel(
        canvas,
        (stats_x1, stats_y1, stats_x2, stats_y2),
        radius=34 * S,
        fill_alpha=15,
        border_alpha=34,
        blur_radius=12,
        shadow_alpha=30,
    )

    draw = ImageDraw.Draw(canvas)
    col_w = (stats_x2 - stats_x1) / 3.0
    for idx in (1, 2):
        dx = int(stats_x1 + col_w * idx)
        draw.line(
            [dx, stats_y1 + 28 * S, dx, stats_y2 - 28 * S],
            fill=(255, 255, 255, 34),
            width=max(2, 2 * S),
        )

    f_label = _load_font(26 * S, bold=False)
    f_date = _load_font(23 * S, bold=False)
    col_max_w = col_w - 28 * S

    # RTL column order: Right = مصرف‌شده, Middle = حجم کل, Left = اعتبار
    used_str = format_volume_compact(used_b, st.digits)
    total_str = tr("card_unlimited") if is_unlimited_volume else format_volume_compact(total_b, st.digits)
    days_shaped = shape_rtl(days_label)

    # Right column: مصرف‌شده
    c_right = stats_x1 + col_w * 2.5
    _draw_text_centered(draw, c_right, stats_y1 + 54 * S, shape_rtl(tr("card_stat_used")), f_label, (168, 196, 214, 210))
    f_used = _fit_font(draw, shape_rtl(used_str), col_max_w, 34, 22, bold=True, scale=S)
    _draw_text_centered(draw, c_right, stats_y1 + 118 * S, shape_rtl(used_str), f_used, (242, 249, 255, 250))

    # Middle column: حجم کل
    c_mid = stats_x1 + col_w * 1.5
    _draw_text_centered(draw, c_mid, stats_y1 + 54 * S, shape_rtl(tr("card_stat_total")), f_label, (168, 196, 214, 210))
    f_total = _fit_font(draw, shape_rtl(total_str), col_max_w, 34, 22, bold=True, scale=S)
    _draw_text_centered(draw, c_mid, stats_y1 + 118 * S, shape_rtl(total_str), f_total, (242, 249, 255, 250))

    # Left column: اعتبار
    c_left = stats_x1 + col_w * 0.5
    _draw_text_centered(draw, c_left, stats_y1 + 54 * S, shape_rtl(tr("card_stat_validity")), f_label, (168, 196, 214, 210))
    days_color = (*palette["danger_end"], 255) if is_expired_time else (242, 249, 255, 250)
    f_days = _fit_font(draw, days_shaped, col_max_w, 34, 22, bold=True, scale=S)
    _draw_text_centered(draw, c_left, stats_y1 + 112 * S, days_shaped, f_days, days_color)
    if date_label:
        _draw_text_centered(draw, c_left, stats_y1 + 168 * S, date_label, f_date, (158, 188, 208, 200))

    # Subtle bottom brand/status bar (clean breathing room, NO URL in image)
    footer_cy = card_y2 + 95 * S
    foot_svc = (d.service_name or st.brand_name or "").strip()
    if foot_svc:
        foot_shaped = shape_rtl(truncate_text(foot_svc, 38))
        f_foot = _fit_font(draw, foot_shaped, W - margin * 2, 25, 18, bold=False, scale=S)
        _draw_text_centered(
            draw,
            W // 2,
            footer_cy,
            foot_shaped,
            f_foot,
            (165, 195, 214, 185),
        )

    # Downscale 2x -> 1x with LANCZOS for razor-sharp edges & anti-aliasing
    final_img = canvas.convert("RGB").resize((FINAL_W, FINAL_H), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    final_img.save(buf, format="PNG", optimize=True)
    if buf.tell() > MAX_PNG_BYTES:
        buf = io.BytesIO()
        final_img.save(buf, format="JPEG", quality=92, optimize=True)
    buf.seek(0)
    return buf


# ── Short-TTL Cache & Async Executor ─────────────────────────────────────────


_CARD_CACHE: OrderedDict[str, tuple[float, bytes, str]] = OrderedDict()
_CARD_CACHE_MAX = 64


def card_cache_key(
    data: UsageCardData | dict[str, Any],
    settings: CardSettings | dict[str, Any] | None = None,
    settings_version: str = "1",
) -> str:
    d = _coerce_data(data)
    st = _coerce_settings(settings)
    # Bucket used_bytes to 1 MB and now_ms to 1 minute so micro-fluctuations reuse cached card
    used_mb = int(d.used_bytes // (1024 * 1024))
    min_bucket = int((d.now_ms or time.time() * 1000) // 60_000)
    payload = {
        "id": str(d.config_id),
        "u": d.username,
        "used_mb": used_mb,
        "total": int(d.total_bytes),
        "exp": int(d.expiry_ms),
        "st": d.status,
        "svc": d.service_name,
        "m": min_bucket,
        "set": [
            st.notice_text,
            st.show_logo,
            st.show_lang_chip,
            st.digits,
            st.calendar,
            st.brand_name,
            st.accent_color,
        ],
        "v": str(settings_version),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def clear_usage_card_cache() -> None:
    _CARD_CACHE.clear()


def render_usage_card_cached(
    data: UsageCardData | dict[str, Any],
    theme: CardTheme | dict[str, Any] | None = None,
    settings: CardSettings | dict[str, Any] | None = None,
    *,
    settings_version: str = "1",
    ttl_seconds: float = 45.0,
    force_refresh: bool = False,
) -> tuple[bytes, str, str]:
    """Return (image_bytes, image_format ('png'|'jpeg'), cache_key)."""
    key = card_cache_key(data, settings, settings_version=settings_version)
    now = time.monotonic()
    if not force_refresh and key in _CARD_CACHE:
        exp_at, img_bytes, fmt = _CARD_CACHE[key]
        if now < exp_at:
            _CARD_CACHE.move_to_end(key)
            return img_bytes, fmt, key

    buf = render_usage_card(data, theme=theme, settings=settings)
    img_bytes = buf.getvalue()
    fmt = "jpeg" if img_bytes[:2] == b"\xff\xd8" else "png"
    if ttl_seconds > 0:
        _CARD_CACHE[key] = (now + ttl_seconds, img_bytes, fmt)
        _CARD_CACHE.move_to_end(key)
        while len(_CARD_CACHE) > _CARD_CACHE_MAX:
            _CARD_CACHE.popitem(last=False)
    return img_bytes, fmt, key


async def render_usage_card_async(
    data: UsageCardData | dict[str, Any],
    theme: CardTheme | dict[str, Any] | None = None,
    settings: CardSettings | dict[str, Any] | None = None,
    *,
    settings_version: str = "1",
    ttl_seconds: float = 45.0,
    force_refresh: bool = False,
) -> tuple[bytes, str, str]:
    """Run usage card rendering in a worker thread so the asyncio event loop is never blocked."""
    return await asyncio.to_thread(
        render_usage_card_cached,
        data,
        theme,
        settings,
        settings_version=settings_version,
        ttl_seconds=ttl_seconds,
        force_refresh=force_refresh,
    )


def card_filename(config_id: int | str, fmt: str = "png") -> str:
    ext = "jpg" if fmt == "jpeg" else "png"
    safe_id = "".join(c for c in str(config_id) if c.isalnum() or c in ("-", "_"))[:24] or "sub"
    return f"usage_{safe_id}.{ext}"


# ── QR Code Generator ────────────────────────────────────────────────────────


def generate_qr_png(url: str) -> io.BytesIO:
    """Generate a clean high-contrast QR PNG for a subscription URL."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=12,
        border=3,
    )
    qr.add_data(url or "")
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0b1f2d", back_color="#ffffff").convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


async def generate_qr_png_async(url: str) -> bytes:
    buf = await asyncio.to_thread(generate_qr_png, url)
    return buf.getvalue()


# ── DB Settings Loader ───────────────────────────────────────────────────────


def load_card_settings_from_db(get_setting_fn, default_brand_fn=None) -> tuple[CardSettings, str]:
    """Load CardSettings from bot_settings table and return (CardSettings, settings_version)."""
    enabled = (get_setting_fn("usage_card_enabled", "1") or "1").strip() != "0"
    notice = (get_setting_fn("usage_card_notice_text", "روزانه آپدیت می‌شود") or "").strip()
    show_logo = (get_setting_fn("usage_card_show_logo", "1") or "1").strip() != "0"
    show_lang = (get_setting_fn("usage_card_show_lang_chip", "0") or "0").strip() == "1"
    digits = (get_setting_fn("usage_card_digits", "fa") or "fa").strip().lower()
    if digits not in ("fa", "en"):
        digits = "fa"
    calendar = (get_setting_fn("usage_card_calendar", "jalali") or "jalali").strip().lower()
    if calendar not in ("jalali", "gregorian"):
        calendar = "jalali"
    explicit_brand = (get_setting_fn("usage_card_brand_name", "") or "").strip()
    fallback_brand = (default_brand_fn() or "").strip() if callable(default_brand_fn) else ""
    brand = explicit_brand or fallback_brand
    accent = (get_setting_fn("usage_card_accent_color", "") or "").strip()
    version = (get_setting_fn("usage_card_version", "1") or "1").strip()

    return (
        CardSettings(
            enabled=enabled,
            notice_text=notice,
            show_logo=show_logo,
            show_lang_chip=show_lang,
            lang_code="FA" if digits == "fa" else "EN",
            digits=digits,
            calendar=calendar,
            brand_name=brand,
            brand_is_explicit=bool(explicit_brand),
            accent_color=accent,
        ),
        version,
    )
