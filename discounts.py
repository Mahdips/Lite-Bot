"""Feature 2: Full discount code system (validation, atomic reservation, redemption on payment approval, release on cancel/reject/expire, batch generation, stats & CSV export)."""

from __future__ import annotations

import csv
import io
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

import jdatetime

from texts import t as tr

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_VALID_RE = re.compile(r"^[A-Z0-9_-]{2,40}$")

_FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


@dataclass
class DiscountValidationResult:
    valid: bool
    error_key: str | None = None
    error_message: str | None = None
    code_row: dict | None = None
    original_amount: float = 0.0
    discount_amount: float = 0.0
    final_amount: float = 0.0


def normalize_code(raw: str | None) -> str:
    """Normalize a user-entered or admin-entered discount code (uppercase ASCII, Persian/Arabic digits converted)."""
    s = (raw or "").strip().translate(_FA_DIGITS)
    s = re.sub(r"\s+", "", s).upper()
    return s


def is_valid_code_format(code: str) -> bool:
    return bool(CODE_VALID_RE.match(code))


def generate_random_code(prefix: str = "", length: int = 8) -> str:
    clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "", (prefix or "").strip().upper())[:16]
    body_len = max(4, min(24, int(length)))
    body = "".join(secrets.choice(CODE_ALPHABET) for _ in range(body_len))
    if clean_prefix:
        return f"{clean_prefix}-{body}"[:40]
    return body


def parse_product_ids(raw: str | list[int] | None) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        out = []
        for item in raw:
            try:
                val = int(item)
                if val > 0 and val not in out:
                    out.append(val)
            except (TypeError, ValueError):
                pass
        return out
    text = str(raw).strip().translate(_FA_DIGITS)
    if not text:
        return []
    out = []
    for part in re.split(r"[\s,،;]+", text):
        if part.isdigit():
            val = int(part)
            if val > 0 and val not in out:
                out.append(val)
    return out


def serialize_product_ids(ids: str | list[int] | None) -> str | None:
    cleaned = parse_product_ids(ids)
    if not cleaned:
        return None
    return ",".join(str(i) for i in cleaned)


def deserialize_product_ids(raw: str | None) -> list[int]:
    return parse_product_ids(raw)


def parse_datetime_input(raw: str | None, *, end_of_day: bool = False) -> str | None:
    """Parse Gregorian or Jalali date/datetime input into canonical ISO 'YYYY-MM-DDTHH:MM:SS'."""
    text = (raw or "").strip().translate(_FA_DIGITS)
    if not text:
        return None

    # Normalize separators
    text = text.replace("/", "-").replace(".", "-")
    # Extract date + optional time
    m = re.match(
        r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?$",
        text,
    )
    if not m:
        raise ValueError("فرمت تاریخ نامعتبر است. مثال معتبر: 1405-12-29 یا 2026-12-31")

    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    has_time = m.group(4) is not None
    hour = int(m.group(4)) if has_time else (23 if end_of_day else 0)
    minute = int(m.group(5)) if has_time else (59 if end_of_day else 0)
    second = int(m.group(6)) if (has_time and m.group(6) is not None) else (59 if (end_of_day and not has_time) else 0)

    if 1300 <= year <= 1550:
        g = jdatetime.datetime(year, month, day, hour, minute, second).togregorian()
        return g.isoformat(timespec="seconds")
    dt = datetime(year, month, day, hour, minute, second)
    return dt.isoformat(timespec="seconds")


def format_iso_for_display(iso_str: str | None, calendar: str = "jalali") -> str:
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "").replace(" ", "T"))
    except ValueError:
        return str(iso_str)[:16]
    if calendar == "jalali":
        jd = jdatetime.datetime.fromgregorian(datetime=dt)
        return jd.strftime("%Y/%m/%d %H:%M")
    return dt.strftime("%Y-%m-%d %H:%M")


def calculate_discount_amount(
    original_amount: float,
    discount_type: str,
    discount_value: float,
    max_discount_amount: float | None = None,
) -> float:
    """Compute discount amount safely, respecting percentage caps and floor of 0."""
    orig = max(0.0, float(original_amount))
    val = max(0.0, float(discount_value))
    if orig <= 0 or val <= 0:
        return 0.0
    if discount_type == "percent":
        pct = min(100.0, val)
        disc = orig * (pct / 100.0)
        if max_discount_amount is not None and float(max_discount_amount) > 0:
            disc = min(disc, float(max_discount_amount))
    elif discount_type == "fixed":
        disc = val
    else:
        return 0.0
    disc = min(orig, max(0.0, round(disc)))
    return float(disc)


def _cleanup_stale_reservations_in_tx(connection, now_iso: str, code_id: int | None = None) -> int:
    """Release reservations tied to expired, cancelled, rejected, or missing orders."""
    params: list = []
    code_filter = ""
    if code_id is not None:
        code_filter = "AND dr.code_id = ?"
        params.append(int(code_id))

    stale_rows = connection.execute(
        f"""
        SELECT dr.id, dr.code_id, dr.order_id
        FROM discount_redemptions dr
        LEFT JOIN orders o ON o.id = dr.order_id
        WHERE dr.status = 'reserved'
          {code_filter}
          AND (
              o.id IS NULL
              OR o.status IN ('cancelled', 'rejected', 'expired')
              OR (o.status = 'pending_payment' AND o.expires_at IS NOT NULL AND o.expires_at <= ?)
          )
        """,
        (*params, now_iso),
    ).fetchall()

    released = 0
    for row in stale_rows:
        cur = connection.execute(
            "UPDATE discount_redemptions SET status = 'released', released_at = ? WHERE id = ? AND status = 'reserved'",
            (now_iso, row["id"]),
        )
        if cur.rowcount > 0:
            connection.execute(
                """
                UPDATE discount_codes
                SET reserved_count = MAX(0, reserved_count - 1), updated_at = ?
                WHERE id = ?
                """,
                (now_iso, row["code_id"]),
            )
            released += 1
    return released


def _evaluate_code_on_connection(
    connection,
    *,
    code: str,
    telegram_id: int,
    product_id: int,
    original_amount: float,
    now_iso: str,
    exclude_order_id: int | None = None,
    check_race_msg: bool = False,
) -> DiscountValidationResult:
    norm = normalize_code(code)
    orig = max(0.0, float(original_amount))
    if not norm or not is_valid_code_format(norm):
        return DiscountValidationResult(
            valid=False,
            error_key="discount_err_not_found",
            error_message=tr("discount_err_not_found"),
            original_amount=orig,
            final_amount=orig,
        )

    row = connection.execute(
        "SELECT * FROM discount_codes WHERE UPPER(code) = ?",
        (norm,),
    ).fetchone()
    if row is None:
        return DiscountValidationResult(
            valid=False,
            error_key="discount_err_not_found",
            error_message=tr("discount_err_not_found"),
            original_amount=orig,
            final_amount=orig,
        )

    code_dict = dict(row)

    if not int(code_dict.get("active") or 0):
        return DiscountValidationResult(
            valid=False,
            error_key="discount_err_inactive",
            error_message=tr("discount_err_inactive"),
            code_row=code_dict,
            original_amount=orig,
            final_amount=orig,
        )

    starts_at = code_dict.get("starts_at")
    if starts_at and str(starts_at) > now_iso:
        return DiscountValidationResult(
            valid=False,
            error_key="discount_err_not_started",
            error_message=tr("discount_err_not_started"),
            code_row=code_dict,
            original_amount=orig,
            final_amount=orig,
        )

    expires_at = code_dict.get("expires_at")
    if expires_at and str(expires_at) < now_iso:
        return DiscountValidationResult(
            valid=False,
            error_key="discount_err_expired",
            error_message=tr("discount_err_expired"),
            code_row=code_dict,
            original_amount=orig,
            final_amount=orig,
        )

    allowed_ids = deserialize_product_ids(code_dict.get("allowed_product_ids"))
    if allowed_ids and int(product_id) not in allowed_ids:
        return DiscountValidationResult(
            valid=False,
            error_key="discount_err_product_not_allowed",
            error_message=tr("discount_err_product_not_allowed"),
            code_row=code_dict,
            original_amount=orig,
            final_amount=orig,
        )

    if int(code_dict.get("new_users_only") or 0):
        paid_row = connection.execute(
            "SELECT COUNT(*) AS cnt FROM orders WHERE telegram_id = ? AND status = 'approved'",
            (int(telegram_id),),
        ).fetchone()
        if paid_row and int(paid_row["cnt"]) > 0:
            return DiscountValidationResult(
                valid=False,
                error_key="discount_err_new_users_only",
                error_message=tr("discount_err_new_users_only"),
                code_row=code_dict,
                original_amount=orig,
                final_amount=orig,
            )

    min_amount = float(code_dict.get("min_order_amount") or 0)
    if min_amount > 0 and orig < min_amount:
        return DiscountValidationResult(
            valid=False,
            error_key="discount_err_min_amount",
            error_message=tr("discount_err_min_amount", min_amount=f"{min_amount:,.0f}"),
            code_row=code_dict,
            original_amount=orig,
            final_amount=orig,
        )

    # Check total usage limit (used_count + active reserved_count)
    total_limit = code_dict.get("usage_limit_total")
    if total_limit is not None:
        used_c = int(code_dict.get("used_count") or 0)
        res_c = int(code_dict.get("reserved_count") or 0)
        # If this exact order already holds a reservation on this code, don't double-count it
        same_order_res = 0
        if exclude_order_id is not None:
            r_same = connection.execute(
                "SELECT COUNT(*) AS cnt FROM discount_redemptions WHERE code_id = ? AND order_id = ? AND status = 'reserved'",
                (code_dict["id"], int(exclude_order_id)),
            ).fetchone()
            same_order_res = int(r_same["cnt"]) if r_same else 0
        if (used_c + max(0, res_c - same_order_res)) >= int(total_limit):
            err_k = "discount_err_race_exhausted" if check_race_msg else "discount_err_total_limit"
            return DiscountValidationResult(
                valid=False,
                error_key=err_k,
                error_message=tr(err_k),
                code_row=code_dict,
                original_amount=orig,
                final_amount=orig,
            )

    # Check per-user usage limit
    user_limit = code_dict.get("usage_limit_per_user")
    if user_limit is not None:
        if exclude_order_id is not None:
            u_row = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM discount_redemptions
                WHERE code_id = ? AND telegram_id = ? AND status IN ('reserved', 'used')
                  AND order_id != ?
                """,
                (code_dict["id"], int(telegram_id), int(exclude_order_id)),
            ).fetchone()
        else:
            u_row = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM discount_redemptions
                WHERE code_id = ? AND telegram_id = ? AND status IN ('reserved', 'used')
                """,
                (code_dict["id"], int(telegram_id)),
            ).fetchone()
        if u_row and int(u_row["cnt"]) >= int(user_limit):
            return DiscountValidationResult(
                valid=False,
                error_key="discount_err_user_limit",
                error_message=tr("discount_err_user_limit"),
                code_row=code_dict,
                original_amount=orig,
                final_amount=orig,
            )

    disc_amt = calculate_discount_amount(
        orig,
        code_dict["discount_type"],
        float(code_dict["discount_value"]),
        code_dict.get("max_discount_amount"),
    )
    if disc_amt <= 0:
        return DiscountValidationResult(
            valid=False,
            error_key="discount_err_zero_discount",
            error_message=tr("discount_err_zero_discount"),
            code_row=code_dict,
            original_amount=orig,
            final_amount=orig,
        )

    final_amt = max(0.0, orig - disc_amt)
    return DiscountValidationResult(
        valid=True,
        code_row=code_dict,
        original_amount=orig,
        discount_amount=disc_amt,
        final_amount=final_amt,
    )


def validate_discount_code(
    db_factory: Callable,
    *,
    code: str,
    telegram_id: int,
    product_id: int,
    original_amount: float,
    now_dt: datetime | None = None,
    exclude_order_id: int | None = None,
) -> DiscountValidationResult:
    """Validate a discount code without modifying DB (read-only pre-check)."""
    now_iso = (now_dt or datetime.now()).isoformat(timespec="seconds")
    connection = db_factory()
    try:
        return _evaluate_code_on_connection(
            connection,
            code=code,
            telegram_id=telegram_id,
            product_id=product_id,
            original_amount=original_amount,
            now_iso=now_iso,
            exclude_order_id=exclude_order_id,
        )
    finally:
        connection.close()


def release_order_discount_in_tx(connection, order_id: int, now_iso: str | None = None) -> str | None:
    """Release any active ('reserved') discount redemption for an order inside an existing transaction.
    Returns the released code string if one was released, else None.
    """
    ts = now_iso or datetime.now().isoformat(timespec="seconds")
    row = connection.execute(
        "SELECT id, code_id, code FROM discount_redemptions WHERE order_id = ? AND status = 'reserved'",
        (int(order_id),),
    ).fetchone()
    if row is None:
        return None
    cur = connection.execute(
        "UPDATE discount_redemptions SET status = 'released', released_at = ? WHERE id = ? AND status = 'reserved'",
        (ts, row["id"]),
    )
    if cur.rowcount > 0:
        connection.execute(
            "UPDATE discount_codes SET reserved_count = MAX(0, reserved_count - 1), updated_at = ? WHERE id = ?",
            (ts, row["code_id"]),
        )
        return row["code"]
    return None


def consume_order_discount_in_tx(connection, order_id: int, now_iso: str | None = None) -> str | None:
    """Convert a 'reserved' redemption to 'used' inside an existing payment-approval transaction.
    Idempotent: calling twice for the same order counts it only once.
    """
    ts = now_iso or datetime.now().isoformat(timespec="seconds")
    row = connection.execute(
        "SELECT id, code_id, code FROM discount_redemptions WHERE order_id = ? AND status = 'reserved'",
        (int(order_id),),
    ).fetchone()
    if row is None:
        return None
    cur = connection.execute(
        "UPDATE discount_redemptions SET status = 'used', used_at = ? WHERE id = ? AND status = 'reserved'",
        (ts, row["id"]),
    )
    if cur.rowcount > 0:
        connection.execute(
            """
            UPDATE discount_codes
            SET reserved_count = MAX(0, reserved_count - 1),
                used_count = used_count + 1,
                updated_at = ?
            WHERE id = ?
            """,
            (ts, row["code_id"]),
        )
        return row["code"]
    return None


def reserve_discount_for_order(
    db_factory: Callable,
    *,
    order_id: int,
    telegram_id: int,
    product_id: int,
    code: str,
    original_amount: float,
    now_dt: datetime | None = None,
) -> DiscountValidationResult:
    """Atomically validate and reserve a discount code for a pending_payment order.
    Uses BEGIN IMMEDIATE to prevent race conditions on the last remaining usage slot.
    """
    now_iso = (now_dt or datetime.now()).isoformat(timespec="seconds")
    connection = db_factory()
    try:
        connection.execute("BEGIN IMMEDIATE")

        order = connection.execute(
            "SELECT * FROM orders WHERE id = ? AND telegram_id = ?",
            (int(order_id), int(telegram_id)),
        ).fetchone()
        if order is None or order["status"] != "pending_payment":
            connection.rollback()
            return DiscountValidationResult(
                valid=False,
                error_key="discount_err_not_found",
                error_message="سفارش در وضعیت انتظار پرداخت نیست.",
            )

        # Clean up any stale/expired reservations for this code first
        _cleanup_stale_reservations_in_tx(connection, now_iso)

        # Release previous reservation if this order already had another (or same) code
        release_order_discount_in_tx(connection, order_id, now_iso)

        res = _evaluate_code_on_connection(
            connection,
            code=code,
            telegram_id=telegram_id,
            product_id=product_id,
            original_amount=original_amount,
            now_iso=now_iso,
            exclude_order_id=order_id,
            check_race_msg=True,
        )
        if not res.valid or res.code_row is None:
            connection.rollback()
            return res

        code_id = int(res.code_row["id"])
        canonical_code = res.code_row["code"]

        connection.execute(
            """
            UPDATE orders
            SET discount_code = ?,
                discount_code_id = ?,
                original_amount = ?,
                discount_amount = ?,
                amount = ?
            WHERE id = ? AND status = 'pending_payment'
            """,
            (
                canonical_code,
                code_id,
                res.original_amount,
                res.discount_amount,
                res.final_amount,
                int(order_id),
            ),
        )
        connection.execute(
            """
            UPDATE discount_codes
            SET reserved_count = reserved_count + 1, updated_at = ?
            WHERE id = ?
            """,
            (now_iso, code_id),
        )
        connection.execute(
            """
            INSERT INTO discount_redemptions (
                code_id, code, telegram_id, order_id,
                original_amount, discount_amount, final_amount,
                status, reserved_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'reserved', ?)
            """,
            (
                code_id,
                canonical_code,
                int(telegram_id),
                int(order_id),
                res.original_amount,
                res.discount_amount,
                res.final_amount,
                now_iso,
            ),
        )
        connection.commit()
        return res
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def remove_discount_from_order(
    db_factory: Callable,
    *,
    order_id: int,
    telegram_id: int,
    now_dt: datetime | None = None,
) -> tuple[bool, float]:
    """Remove an applied discount from a pending_payment order and restore original_amount."""
    now_iso = (now_dt or datetime.now()).isoformat(timespec="seconds")
    connection = db_factory()
    try:
        connection.execute("BEGIN IMMEDIATE")
        order = connection.execute(
            "SELECT * FROM orders WHERE id = ? AND telegram_id = ? AND status = 'pending_payment'",
            (int(order_id), int(telegram_id)),
        ).fetchone()
        if order is None:
            connection.rollback()
            return False, 0.0

        restored_amount = (
            float(order["original_amount"])
            if order["original_amount"] is not None
            else float(order["amount"])
        )
        release_order_discount_in_tx(connection, order_id, now_iso)
        connection.execute(
            """
            UPDATE orders
            SET discount_code = NULL,
                discount_code_id = NULL,
                original_amount = NULL,
                discount_amount = 0,
                amount = ?
            WHERE id = ? AND status = 'pending_payment'
            """,
            (restored_amount, int(order_id)),
        )
        connection.commit()
        return True, restored_amount
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def release_order_discount(db_factory: Callable, order_id: int, now_dt: datetime | None = None) -> str | None:
    """Standalone transactional helper to release a reserved discount for a cancelled/rejected/expired order."""
    now_iso = (now_dt or datetime.now()).isoformat(timespec="seconds")
    connection = db_factory()
    try:
        connection.execute("BEGIN IMMEDIATE")
        released_code = release_order_discount_in_tx(connection, order_id, now_iso)
        connection.commit()
        return released_code
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# =========================================================
# Admin CRUD, Batch Generator, Stats & CSV Export
# =========================================================


def create_discount_code(
    db_factory: Callable,
    now_text_fn: Callable[[], str],
    *,
    code: str,
    discount_type: str,
    discount_value: float,
    max_discount_amount: float | None = None,
    starts_at: str | None = None,
    expires_at: str | None = None,
    usage_limit_total: int | None = None,
    usage_limit_per_user: int | None = None,
    min_order_amount: float = 0.0,
    allowed_product_ids: str | list[int] | None = None,
    new_users_only: bool = False,
    active: bool = True,
    note: str | None = None,
) -> tuple[dict | None, str | None]:
    norm = normalize_code(code)
    if not is_valid_code_format(norm):
        return None, "فرمت کد نامعتبر است (۲ تا ۴۰ کاراکتر انگلیسی، عدد، خط تیره یا آندرلاین)."
    if discount_type not in ("percent", "fixed"):
        return None, "نوع تخفیف باید درصدی یا مبلغ ثابت باشد."
    if float(discount_value) <= 0:
        return None, "مقدار تخفیف باید بزرگ‌تر از صفر باشد."
    if discount_type == "percent" and float(discount_value) > 100:
        return None, "درصد تخفیف نمی‌تواند بیشتر از ۱۰۰ باشد."

    ts = now_text_fn()
    prod_str = serialize_product_ids(allowed_product_ids)
    connection = db_factory()
    try:
        exists = connection.execute("SELECT id FROM discount_codes WHERE UPPER(code) = ?", (norm,)).fetchone()
        if exists:
            return None, f"کد تخفیف «{norm}» قبلاً ثبت شده است."
        cur = connection.execute(
            """
            INSERT INTO discount_codes (
                code, discount_type, discount_value, max_discount_amount,
                starts_at, expires_at, usage_limit_total, usage_limit_per_user,
                min_order_amount, allowed_product_ids, new_users_only,
                active, note, used_count, reserved_count, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
            """,
            (
                norm,
                discount_type,
                float(discount_value),
                float(max_discount_amount) if max_discount_amount else None,
                starts_at or None,
                expires_at or None,
                int(usage_limit_total) if usage_limit_total else None,
                int(usage_limit_per_user) if usage_limit_per_user else None,
                max(0.0, float(min_order_amount or 0)),
                prod_str,
                1 if new_users_only else 0,
                1 if active else 0,
                (note or "").strip()[:250] or None,
                ts,
                ts,
            ),
        )
        connection.commit()
        row = connection.execute("SELECT * FROM discount_codes WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row), None
    finally:
        connection.close()


def create_discount_codes_batch(
    db_factory: Callable,
    now_text_fn: Callable[[], str],
    *,
    count: int,
    prefix: str = "",
    random_length: int = 8,
    discount_type: str,
    discount_value: float,
    max_discount_amount: float | None = None,
    starts_at: str | None = None,
    expires_at: str | None = None,
    usage_limit_total: int | None = 1,
    usage_limit_per_user: int | None = 1,
    min_order_amount: float = 0.0,
    allowed_product_ids: str | list[int] | None = None,
    new_users_only: bool = False,
    active: bool = True,
    note: str | None = None,
) -> tuple[list[dict], str | None]:
    n = max(1, min(200, int(count)))
    ts = now_text_fn()
    prod_str = serialize_product_ids(allowed_product_ids)
    created: list[dict] = []

    connection = db_factory()
    try:
        connection.execute("BEGIN IMMEDIATE")
        for _ in range(n):
            # Find unique code
            chosen = None
            for _attempt in range(30):
                cand = generate_random_code(prefix=prefix, length=random_length)
                if not is_valid_code_format(cand):
                    continue
                if not connection.execute("SELECT 1 FROM discount_codes WHERE UPPER(code) = ?", (cand,)).fetchone():
                    chosen = cand
                    break
            if not chosen:
                connection.rollback()
                return [], "تولید کد یکتا ناموفق بود؛ پیشوند کوتاه‌تری انتخاب کنید."

            cur = connection.execute(
                """
                INSERT INTO discount_codes (
                    code, discount_type, discount_value, max_discount_amount,
                    starts_at, expires_at, usage_limit_total, usage_limit_per_user,
                    min_order_amount, allowed_product_ids, new_users_only,
                    active, note, used_count, reserved_count, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    chosen,
                    discount_type,
                    float(discount_value),
                    float(max_discount_amount) if max_discount_amount else None,
                    starts_at or None,
                    expires_at or None,
                    int(usage_limit_total) if usage_limit_total else None,
                    int(usage_limit_per_user) if usage_limit_per_user else None,
                    max(0.0, float(min_order_amount or 0)),
                    prod_str,
                    1 if new_users_only else 0,
                    1 if active else 0,
                    (note or "").strip()[:250] or None,
                    ts,
                    ts,
                ),
            )
            row = connection.execute("SELECT * FROM discount_codes WHERE id = ?", (cur.lastrowid,)).fetchone()
            created.append(dict(row))
        connection.commit()
        return created, None
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def toggle_discount_code(db_factory: Callable, now_text_fn: Callable[[], str], code_id: int) -> bool | None:
    """Toggle active state without deleting the code. Returns new active boolean or None if not found."""
    ts = now_text_fn()
    connection = db_factory()
    try:
        row = connection.execute("SELECT id, active FROM discount_codes WHERE id = ?", (int(code_id),)).fetchone()
        if row is None:
            return None
        new_val = 0 if int(row["active"]) else 1
        connection.execute(
            "UPDATE discount_codes SET active = ?, updated_at = ? WHERE id = ?",
            (new_val, ts, int(code_id)),
        )
        connection.commit()
        return bool(new_val)
    finally:
        connection.close()


def delete_discount_code(db_factory: Callable, code_id: int) -> tuple[bool, str]:
    """Delete a never-used discount code, or deactivate it safely if it already has usage history."""
    ts = datetime.now().isoformat(timespec="seconds")
    connection = db_factory()
    try:
        connection.execute("BEGIN IMMEDIATE")
        _cleanup_stale_reservations_in_tx(connection, ts, code_id=int(code_id))
        row = connection.execute("SELECT * FROM discount_codes WHERE id = ?", (int(code_id),)).fetchone()
        if row is None:
            connection.rollback()
            return False, "کد تخفیف پیدا نشد."
        used = int(row["used_count"] or 0)
        hist = connection.execute(
            "SELECT COUNT(*) AS cnt FROM discount_redemptions WHERE code_id = ?",
            (int(code_id),),
        ).fetchone()
        if used > 0 or (hist and int(hist["cnt"]) > 0):
            connection.execute(
                "UPDATE discount_codes SET active = 0, updated_at = ? WHERE id = ?",
                (ts, int(code_id)),
            )
            connection.commit()
            return True, "این کد سابقه استفاده دارد؛ به‌جای حذف، غیرفعال شد تا گزارش‌های مالی حفظ شود."
        connection.execute("DELETE FROM discount_codes WHERE id = ?", (int(code_id),))
        connection.commit()
        return True, "کد تخفیف با موفقیت حذف شد."
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def compute_code_status(row: dict, now_iso: str | None = None) -> str:
    """Derive lifecycle badge: 'active', 'inactive', 'scheduled', 'expired', 'exhausted'."""
    now_ts = now_iso or datetime.now().isoformat(timespec="seconds")
    if not int(row.get("active") or 0):
        return "inactive"
    if row.get("starts_at") and str(row["starts_at"]) > now_ts:
        return "scheduled"
    if row.get("expires_at") and str(row["expires_at"]) < now_ts:
        return "expired"
    total_limit = row.get("usage_limit_total")
    if total_limit is not None and int(row.get("used_count") or 0) >= int(total_limit):
        return "exhausted"
    return "active"


def list_discount_codes(
    db_factory: Callable,
    *,
    filter_status: str = "all",
    search: str = "",
    sort_by: str = "newest",
    calendar: str = "jalali",
) -> list[dict]:
    now_ts = datetime.now().isoformat(timespec="seconds")
    connection = db_factory()
    try:
        where = []
        params: list = []
        if search.strip():
            like = f"%{search.strip()}%"
            where.append("(code LIKE ? OR COALESCE(note, '') LIKE ?)")
            params.extend([like, like])
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        order_sql = {
            "most_used": "used_count DESC, id DESC",
            "expiring_soon": "CASE WHEN expires_at IS NULL THEN 1 ELSE 0 END, expires_at ASC, id DESC",
            "oldest": "id ASC",
        }.get(sort_by, "id DESC")

        rows = connection.execute(
            f"""
            SELECT dc.*,
                   COALESCE((
                       SELECT SUM(dr.discount_amount)
                       FROM discount_redemptions dr
                       WHERE dr.code_id = dc.id AND dr.status = 'used'
                   ), 0) AS total_discount_given
            FROM discount_codes dc
            {where_sql}
            ORDER BY {order_sql}
            """,
            params,
        ).fetchall()

        out = []
        for r in rows:
            d = dict(r)
            d["status_key"] = compute_code_status(d, now_ts)
            d["starts_at_display"] = format_iso_for_display(d.get("starts_at"), calendar)
            d["expires_at_display"] = format_iso_for_display(d.get("expires_at"), calendar)
            d["allowed_ids_list"] = deserialize_product_ids(d.get("allowed_product_ids"))
            if filter_status != "all" and d["status_key"] != filter_status:
                continue
            out.append(d)
        return out
    finally:
        connection.close()


def get_discount_summary_stats(db_factory: Callable) -> dict:
    connection = db_factory()
    try:
        row = connection.execute(
            """
            SELECT
                COUNT(*) AS total_codes,
                SUM(CASE WHEN active = 1 THEN 1 ELSE 0 END) AS active_codes,
                SUM(COALESCE(used_count, 0)) AS total_redemptions,
                SUM(COALESCE(reserved_count, 0)) AS active_reservations
            FROM discount_codes
            """
        ).fetchone()
        amt_row = connection.execute(
            "SELECT COALESCE(SUM(discount_amount), 0) AS total_given FROM discount_redemptions WHERE status = 'used'"
        ).fetchone()
        return {
            "total_codes": int(row["total_codes"] or 0),
            "active_codes": int(row["active_codes"] or 0),
            "total_redemptions": int(row["total_redemptions"] or 0),
            "active_reservations": int(row["active_reservations"] or 0),
            "total_discount_given": float(amt_row["total_given"] or 0),
        }
    finally:
        connection.close()


def export_discount_codes_csv(
    db_factory: Callable,
    *,
    filter_status: str = "all",
    search: str = "",
) -> bytes:
    rows = list_discount_codes(db_factory, filter_status=filter_status, search=search)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "ID",
        "Code",
        "Type",
        "Value",
        "MaxDiscount",
        "MinOrder",
        "UsedCount",
        "ReservedCount",
        "TotalLimit",
        "PerUserLimit",
        "NewUsersOnly",
        "AllowedProducts",
        "StartsAt",
        "ExpiresAt",
        "Active",
        "Status",
        "TotalDiscountGiven",
        "Note",
    ])
    for r in rows:
        writer.writerow([
            r["id"],
            r["code"],
            r["discount_type"],
            r["discount_value"],
            r.get("max_discount_amount") or "",
            r.get("min_order_amount") or 0,
            r.get("used_count") or 0,
            r.get("reserved_count") or 0,
            r.get("usage_limit_total") if r.get("usage_limit_total") is not None else "unlimited",
            r.get("usage_limit_per_user") if r.get("usage_limit_per_user") is not None else "unlimited",
            "yes" if r.get("new_users_only") else "no",
            r.get("allowed_product_ids") or "all",
            r.get("starts_at") or "",
            r.get("expires_at") or "",
            "yes" if r.get("active") else "no",
            r.get("status_key") or "",
            r.get("total_discount_given") or 0,
            r.get("note") or "",
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")
