"""Centralized, editable Persian (RTL-safe) texts for Lite Bot features.

Keep all user-facing and admin-facing strings for mandatory channels,
discount codes, usage card rendering, and panel notices in this single module
so wording can be adjusted without hunting across handlers.
"""

from __future__ import annotations

TEXTS: dict[str, str] = {
    # ── Feature 1: Mandatory Channel Membership ─────────────────────────
    "join_prompt_title": "🔒 <b>عضویت در کانال‌های الزامی</b>",
    "join_prompt_body": (
        "برای ادامه استفاده از ربات، ابتدا باید در کانال(های) زیر عضو شوید و "
        "سپس روی دکمه «✅ عضو شدم» بزنید:"
    ),
    "join_channel_fallback_title": "کانال {index}",
    "join_btn_check": "✅ عضو شدم",
    "join_still_missing": (
        "⚠️ هنوز در همه کانال‌های لازم عضو نشده‌اید.\n"
        "لطفاً ابتدا در کانال(های) باقی‌مانده عضو شوید و دوباره دکمه «✅ عضو شدم» را بزنید."
    ),
    "join_verified_continue": (
        "✅ عضویت شما تأیید شد! در حال ادامه..."
    ),
    "join_verified_start": (
        "✅ عضویت شما تأیید شد! خوش آمدید."
    ),
    "join_failopen_admin_alert": (
        "⚠️ <b>هشدار عضویت اجباری (Fail-Open)</b>\n\n"
        "بررسی عضویت برای کانال <b>{title}</b> (<code>{chat_ref}</code>) با خطا مواجه شد:\n"
        "<code>{error}</code>\n\n"
        "برای جلوگیری از قفل‌شدن کاربران، این کانال موقتاً نادیده گرفته شد. "
        "لطفاً دسترسی ادمین ربات در کانال را بررسی کنید."
    ),
    "join_err_invalid_channel": (
        "شناسه کانال نامعتبر است. برای کانال عمومی از @username و برای کانال خصوصی از chat_id عددی (مثل -100...) همراه با لینک دعوت معتبر https://t.me/... استفاده کنید."
    ),
    "join_err_private_needs_link": (
        "برای کانال خصوصی وارد کردن لینک دعوت معتبر (https://t.me/... یا https://telegram.me/...) الزامی است."
    ),
    "join_err_bot_not_admin": (
        "ربات در این کانال ادمین نیست یا به آن دسترسی ندارد. ابتدا ربات را به‌عنوان ادمین به کانال اضافه کنید و دوباره تلاش کنید."
    ),
    "join_err_bot_missing_rights": (
        "ربات ادمین است اما دسترسی مشاهده اعضا / بررسی عضویت در این کانال را ندارد."
    ),
    "join_added_ok": "✅ کانال «{title}» با موفقیت اضافه و تأیید شد.",
    "join_deleted_ok": "🗑 کانال با موفقیت حذف شد.",
    "join_toggled_on": "✅ کانال فعال شد.",
    "join_toggled_off": "⏸ کانال غیرفعال شد.",
    "join_global_on": "✅ سیستم عضویت اجباری روشن شد.",
    "join_global_off": "⏸ سیستم عضویت اجباری خاموش شد.",
    "join_empty_list": "هنوز هیچ کانال الزامی ثبت نشده است.",

    # ── Feature 2: Discount Codes ───────────────────────────────────────
    "discount_btn_apply": "🏷 اعمال کد تخفیف",
    "discount_btn_remove": "❌ حذف کد تخفیف",
    "discount_btn_skip": "ادامه بدون کد تخفیف",
    "discount_prompt": (
        "🏷 <b>کد تخفیف</b>\n\n"
        "کد تخفیف خود را ارسال کنید تا روی مبلغ سفارش اعمال شود:"
    ),
    "discount_btn_cancel": "❌ انصراف",
    "discount_applied": (
        "✅ کد تخفیف <code>{code}</code> اعمال شد!\n"
        "💵 مبلغ اصلی: <s>{original}</s> تومان\n"
        "🏷 تخفیف: <b>−{discount}</b> تومان\n"
        "✅ مبلغ قابل پرداخت: <b>{final}</b> تومان"
    ),
    "discount_removed": "کد تخفیف از سفارش حذف شد و مبلغ به حالت قبل برگشت.",
    "discount_summary_line": (
        "\n🏷 کد تخفیف: <code>{code}</code> (−{discount} تومان)"
    ),
    "discount_err_not_found": "❌ کد تخفیف وارد شده پیدا نشد.",
    "discount_err_inactive": "❌ این کد تخفیف غیرفعال است.",
    "discount_err_not_started": "⏳ زمان استفاده از این کد تخفیف هنوز شروع نشده است.",
    "discount_err_expired": "⌛ مهلت استفاده از این کد تخفیف به پایان رسیده است.",
    "discount_err_total_limit": "🚫 ظرفیت استفاده از این کد تخفیف تکمیل شده است.",
    "discount_err_user_limit": "🚫 شما قبلاً حداکثر مجاز از این کد تخفیف استفاده کرده‌اید.",
    "discount_err_min_amount": (
        "❌ حداقل مبلغ سفارش برای این کد تخفیف {min_amount} تومان است."
    ),
    "discount_err_product_not_allowed": "❌ این کد تخفیف برای محصول انتخاب‌شده معتبر نیست.",
    "discount_err_new_users_only": "❌ این کد تخفیف فقط مخصوص اولین خرید کاربران جدید است.",
    "discount_err_zero_discount": "❌ این کد تخفیف مبلغی از این سفارش کم نمی‌کند.",
    "discount_err_race_exhausted": (
        "🚫 ظرفیت این کد تخفیف هم‌زمان تکمیل شد. لطفاً بدون کد تخفیف ادامه دهید یا کد دیگری بزنید."
    ),
    "discount_released_notice": (
        "ℹ️ رزرو کد تخفیف <code>{code}</code> برای سفارش #{order_id} آزاد شد."
    ),
    "discount_payment_amount_changed": (
        "⚠️ مبلغ این سفارش به‌دلیل تغییر کد تخفیف به‌روز شده است. لطفاً دوباره روش پرداخت را انتخاب کنید."
    ),

    # ── Feature 3: Usage Card Image ─────────────────────────────────────
    "card_greeting": "سلام {name}",
    "card_remaining_unit_gb": "گیگ باقی‌مانده",
    "card_remaining_unit_mb": "مگ باقی‌مانده",
    "card_remaining_unit_tb": "ترابایت باقی‌مانده",
    "card_unlimited": "نامحدود",
    "card_unlimited_short": "∞",
    "card_stat_used": "مصرف‌شده",
    "card_stat_total": "حجم کل",
    "card_stat_validity": "اعتبار",
    "card_days_unit": "روز",
    "card_expired_label": "منقضی شده",
    "card_less_than_day": "کمتر از ۱ روز",
    "card_status_active": "فعال",
    "card_status_expired": "منقضی",
    "card_status_limited": "اتمام حجم",
    "card_status_disabled": "غیرفعال",
    "card_caption_header": "📊 <b>{service}</b>",
    "card_caption_header_vpn": "📊 <b>{service}</b> | 🛡 <b>{vpn}</b>",
    "card_caption_sub": "🔗 لینک اشتراک:\n<code>{url}</code>",
    "card_caption_no_url": "🔗 لینک اشتراک برای این سرویس ثبت نشده است.",
    "card_caption_traffic": "📦 مصرف‌شده: <b>{used}</b> از <b>{total}</b> (باقی‌مانده: <b>{remaining}</b>)",
    "card_caption_expiry": "⏳ اعتبار: <b>{days}</b> (تا {date})",
    "card_caption_expiry_unlimited": "⏳ اعتبار: <b>نامحدود (∞)</b>",
    "card_btn_copy": "📋 کپی لینک",
    "card_btn_qr": "📱 QR",
    "card_btn_refresh": "🔄 بروزرسانی",
    "card_btn_renew": "🔁 تمدید",
    "card_btn_back": "🔙 بازگشت",
    "card_qr_caption": "📱 کد QR اشتراک <b>{service}</b>",
    "card_refresh_unchanged": "✅ اطلاعات اشتراک بدون تغییر است.",
    "card_not_found": "اشتراک مورد نظر پیدا نشد.",
    "card_render_fallback_log": "Usage card render failed for order {order_id}: {error}",

    # ── Feature 4: Web Panel Hardening / Errors ─────────────────────────
    "web_err_csrf": "نشست امنیتی فرم منقضی یا نامعتبر است. لطفاً صفحه را تازه‌سازی کرده و دوباره تلاش کنید.",
    "web_err_404_title": "صفحه پیدا نشد (۴۰۴)",
    "web_err_404_body": "صفحه یا بخش مورد نظر وجود ندارد یا جابه‌جا شده است.",
    "web_err_500_title": "خطای داخلی سرور (۵۰۰)",
    "web_err_500_body": "در پردازش درخواست خطایی رخ داد. جزئیات در لاگ سرور ثبت شد؛ لطفاً دوباره تلاش کنید.",
    "web_back_dashboard": "بازگشت به داشبورد",
}


def t(key: str, **kwargs) -> str:
    """Lookup a Persian text by key and optionally format placeholders safely."""
    template = TEXTS.get(key, key)
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except Exception:
        return template
