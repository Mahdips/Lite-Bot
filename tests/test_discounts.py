"""Comprehensive tests for Feature 2: Discount Code System."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("BOT_TOKEN", "123456:test-token")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("WEB_ONLY", "1")
os.environ.setdefault("WEB_ADMIN_PASSWORD", "testpass")

import bot
import discounts


@pytest.fixture()
def fresh_db(tmp_path, monkeypatch):
    db_path = tmp_path / "discounts_test.db"
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "testpass")
    monkeypatch.setattr(bot, "DATABASE_FILE", str(db_path))
    bot.init_database()
    yield str(db_path)


def _create_user(telegram_id: int, balance: float = 0.0, username: str = "u1"):
    conn = bot.get_db()
    try:
        ts = bot.now_text()
        conn.execute(
            """
            INSERT OR REPLACE INTO users (telegram_id, username, first_name, balance, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (telegram_id, username, f"User {telegram_id}", balance, ts, ts),
        )
        conn.commit()
    finally:
        conn.close()


def _create_order_row(telegram_id: int, product_id: int, amount: float = 100_000, status: str = "pending_payment") -> int:
    conn = bot.get_db()
    try:
        ts = bot.now_text()
        exp = (datetime.now() + timedelta(minutes=30)).isoformat(timespec="seconds")
        cur = conn.execute(
            """
            INSERT INTO orders (
                telegram_id, product_id, amount, original_amount, discount_amount,
                status, created_at, expires_at, duration_days, volume_gb
            )
            VALUES (?, ?, ?, ?, 0, ?, ?, ?, 30, 50)
            """,
            (telegram_id, product_id, amount, amount, status, ts, exp),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _create_panel_product(name="پلن پنلی", price=100000, duration=30, volume=50):
    pid_panel = bot.create_xui_panel("PanelTest", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    cat_id = bot.create_category("CatTest", pid_panel, [1])
    return _create_product(name=name, price=price, duration=duration, volume=volume, category_id=cat_id)


def _create_product(name="پلن ۵۰ گیگ", price=100000, duration=30, volume=50, category_id=None, kind="fixed"):
    conn = bot.get_db()
    try:
        cur = conn.execute(
            """
            INSERT INTO products (name, duration_days, volume_gb, price, active, category_id, kind, created_at)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (name, duration, volume, price, category_id, kind, bot.now_text()),
        )
        pid = int(cur.lastrowid)
        conn.commit()
        if category_id is None:
            conn.execute(
                "INSERT INTO inventory (product_id, config, status, added_at) VALUES (?, ?, 'available', ?)",
                (pid, f"vless://test-config-{pid}", bot.now_text()),
            )
            conn.commit()
        return pid
    finally:
        conn.close()


# ── Pure unit tests ──────────────────────────────────────────────────────────


def test_normalization_and_generation():
    assert discounts.normalize_code("  off-۲۰  ") == "OFF-20"
    assert discounts.normalize_code("  summer 1405 ") == "SUMMER1405"
    assert discounts.is_valid_code_format("OFF-20")
    assert not discounts.is_valid_code_format("A")
    assert not discounts.is_valid_code_format("BAD CODE!")

    gen = discounts.generate_random_code(prefix="norooz", length=6)
    assert gen.startswith("NOROOZ-")
    assert discounts.is_valid_code_format(gen)


def test_parse_datetime_jalali_and_gregorian():
    j_iso = discounts.parse_datetime_input("1405/12/29", end_of_day=True)
    assert j_iso is not None
    assert j_iso.startswith("2027-03-20T23:59:59")

    g_iso = discounts.parse_datetime_input("2026-06-01 09:30", end_of_day=False)
    assert g_iso == "2026-06-01T09:30:00"

    assert discounts.parse_datetime_input("") is None
    with pytest.raises(ValueError):
        discounts.parse_datetime_input("not-a-date")


def test_discount_math_percent_cap_and_floor():
    val = discounts.calculate_discount_amount(
        original_amount=100_000, discount_type="percent", discount_value=50, max_discount_amount=30_000
    )
    assert val == 30_000

    val2 = discounts.calculate_discount_amount(
        original_amount=50_000, discount_type="fixed", discount_value=80_000
    )
    assert val2 == 50_000


# ── Validation rules ─────────────────────────────────────────────────────────


def test_all_validation_rules(fresh_db):
    _create_user(101)
    p1 = _create_product("پلن اول", price=100_000)
    p2 = _create_product("پلن دوم", price=200_000)

    now = datetime.now().replace(microsecond=0)
    future_start = (now + timedelta(days=2)).isoformat(timespec="seconds")
    future_end = (now + timedelta(days=5)).isoformat(timespec="seconds")
    past_start = (now - timedelta(days=5)).isoformat(timespec="seconds")
    past_end = (now - timedelta(days=1)).isoformat(timespec="seconds")

    # 1. Not found
    r = discounts.validate_discount_code(
        bot.get_db, code="NOPE", telegram_id=101, product_id=p1, original_amount=100_000
    )
    assert not r.valid and r.error_key == "discount_err_not_found"

    # 2. Inactive
    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="OFFINACT", discount_type="percent", discount_value=20, active=False
    )
    r = discounts.validate_discount_code(
        bot.get_db, code="offinact", telegram_id=101, product_id=p1, original_amount=100_000
    )
    assert not r.valid and r.error_key == "discount_err_inactive"

    # 3. Scheduled (not started)
    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="SOON20", discount_type="percent", discount_value=20,
        starts_at=future_start, expires_at=future_end
    )
    r = discounts.validate_discount_code(
        bot.get_db, code="SOON20", telegram_id=101, product_id=p1, original_amount=100_000
    )
    assert not r.valid and r.error_key == "discount_err_not_started"

    # 4. Expired
    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="OLD20", discount_type="percent", discount_value=20,
        starts_at=past_start, expires_at=past_end
    )
    r = discounts.validate_discount_code(
        bot.get_db, code="OLD20", telegram_id=101, product_id=p1, original_amount=100_000
    )
    assert not r.valid and r.error_key == "discount_err_expired"

    # 5. Minimum order amount
    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="MIN150", discount_type="fixed", discount_value=20_000,
        min_order_amount=150_000
    )
    r = discounts.validate_discount_code(
        bot.get_db, code="MIN150", telegram_id=101, product_id=p1, original_amount=100_000
    )
    assert not r.valid and r.error_key == "discount_err_min_amount"
    r_ok = discounts.validate_discount_code(
        bot.get_db, code="MIN150", telegram_id=101, product_id=p2, original_amount=200_000
    )
    assert r_ok.valid and r_ok.final_amount == 180_000

    # 6. Restricted product
    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="ONLYP2", discount_type="fixed", discount_value=15_000,
        allowed_product_ids=[p2]
    )
    r = discounts.validate_discount_code(
        bot.get_db, code="ONLYP2", telegram_id=101, product_id=p1, original_amount=100_000
    )
    assert not r.valid and r.error_key == "discount_err_product_not_allowed"
    r_ok = discounts.validate_discount_code(
        bot.get_db, code="ONLYP2", telegram_id=101, product_id=p2, original_amount=200_000
    )
    assert r_ok.valid and r_ok.final_amount == 185_000

    # 7. New users only
    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="NEWBIE", discount_type="percent", discount_value=30,
        new_users_only=True
    )
    assert discounts.validate_discount_code(
        bot.get_db, code="NEWBIE", telegram_id=101, product_id=p1, original_amount=100_000
    ).valid

    _create_user(202, username="returning")
    conn = bot.get_db()
    try:
        ts = bot.now_text()
        conn.execute(
            """
            INSERT INTO orders (telegram_id, product_id, amount, status, created_at, expires_at, duration_days, volume_gb)
            VALUES (202, ?, 100000, 'approved', ?, ?, 30, 50)
            """,
            (p1, ts, ts),
        )
        conn.commit()
    finally:
        conn.close()
    r = discounts.validate_discount_code(
        bot.get_db, code="NEWBIE", telegram_id=202, product_id=p1, original_amount=100_000
    )
    assert not r.valid and r.error_key == "discount_err_new_users_only"


# ── Reservation, release, consumption & race condition ───────────────────────


def test_reservation_lifecycle_and_release_on_cancel_reject(fresh_db):
    _create_user(301, balance=500_000)
    pid = _create_product("پلن تست", price=100_000)

    _, err = discounts.create_discount_code(
        bot.get_db, bot.now_text, code="SAVE25", discount_type="percent", discount_value=25,
        usage_limit_total=2, usage_limit_per_user=1
    )
    assert err is None

    oid = _create_order_row(301, pid, amount=100_000)

    # Reserve code -> order amount drops to 75,000, used_count stays 0, reserved_count becomes 1
    res = discounts.reserve_discount_for_order(
        bot.get_db, order_id=oid, telegram_id=301, product_id=pid, code="save25", original_amount=100_000
    )
    assert res.valid and res.final_amount == 75_000

    conn = bot.get_db()
    try:
        o = conn.execute("SELECT amount, original_amount, discount_amount, discount_code FROM orders WHERE id = ?", (oid,)).fetchone()
        dc = conn.execute("SELECT used_count, reserved_count FROM discount_codes WHERE code = 'SAVE25'").fetchone()
    finally:
        conn.close()
    assert float(o["amount"]) == 75_000
    assert float(o["original_amount"]) == 100_000
    assert float(o["discount_amount"]) == 25_000
    assert o["discount_code"] == "SAVE25"
    assert dc["used_count"] == 0
    assert dc["reserved_count"] == 1

    # Same user cannot reuse on a second order while holding a reservation
    o2_id = _create_order_row(301, pid, amount=100_000)
    res_dup = discounts.reserve_discount_for_order(
        bot.get_db, order_id=o2_id, telegram_id=301, product_id=pid, code="SAVE25", original_amount=100_000
    )
    assert not res_dup.valid and res_dup.error_key == "discount_err_user_limit"

    # Cancel first order -> reservation is released!
    assert bot.cancel_order(oid, 301)
    conn = bot.get_db()
    try:
        dc = conn.execute("SELECT used_count, reserved_count FROM discount_codes WHERE code = 'SAVE25'").fetchone()
    finally:
        conn.close()
    assert dc["used_count"] == 0
    assert dc["reserved_count"] == 0

    # Re-apply to o2 and approve via wallet payment -> used_count becomes 1!
    res2 = discounts.reserve_discount_for_order(
        bot.get_db, order_id=o2_id, telegram_id=301, product_id=pid, code="SAVE25", original_amount=100_000
    )
    assert res2.valid
    pay_res = bot.pay_order_with_wallet(o2_id)
    assert pay_res["success"] is True
    assert float(pay_res["price"]) == 75_000

    conn = bot.get_db()
    try:
        dc = conn.execute("SELECT used_count, reserved_count FROM discount_codes WHERE code = 'SAVE25'").fetchone()
        u = conn.execute("SELECT balance FROM users WHERE telegram_id = 301").fetchone()
        red = conn.execute("SELECT status FROM discount_redemptions WHERE order_id = ?", (o2_id,)).fetchone()
    finally:
        conn.close()
    assert dc["used_count"] == 1
    assert dc["reserved_count"] == 0
    assert float(u["balance"]) == 425_000
    assert red["status"] == "used"

    # Now user 301 tries again -> blocked by per-user limit (used)
    o3_id = _create_order_row(301, pid, amount=100_000)
    res3 = discounts.reserve_discount_for_order(
        bot.get_db, order_id=o3_id, telegram_id=301, product_id=pid, code="SAVE25", original_amount=100_000
    )
    assert not res3.valid and res3.error_key == "discount_err_user_limit"


def test_concurrent_race_condition_last_slot(fresh_db):
    """Multiple concurrent threads competing for the final slot of a code: exactly 1 must win."""
    pid = _create_product("پلن ریس", price=100_000)
    order_ids = []
    for uid in range(500, 506):
        _create_user(uid)
        oid = _create_order_row(uid, pid, amount=100_000)
        order_ids.append((uid, oid))

    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="FLASH1", discount_type="fixed", discount_value=40_000,
        usage_limit_total=1, usage_limit_per_user=1
    )

    barrier = threading.Barrier(len(order_ids))

    def _try_apply(pair):
        uid, oid = pair
        barrier.wait()
        return discounts.reserve_discount_for_order(
            bot.get_db, order_id=oid, telegram_id=uid, product_id=pid, code="FLASH1", original_amount=100_000
        )

    with ThreadPoolExecutor(max_workers=len(order_ids)) as pool:
        results = list(pool.map(_try_apply, order_ids))

    winners = [r for r in results if r.valid]
    losers = [r for r in results if not r.valid]
    assert len(winners) == 1
    assert len(losers) == len(order_ids) - 1

    conn = bot.get_db()
    try:
        dc = conn.execute("SELECT used_count, reserved_count FROM discount_codes WHERE code = 'FLASH1'").fetchone()
    finally:
        conn.close()
    assert dc["used_count"] == 0
    assert dc["reserved_count"] == 1


def test_reseller_price_plus_discount_stacking(fresh_db):
    """Reseller discount applies first in create_order, then coupon applies on top."""
    _create_user(601)
    pid = _create_panel_product("پلن نماینده", price=100_000)
    conn = bot.get_db()
    try:
        conn.execute(
            "INSERT INTO resellers (telegram_id, discount_percent, active, created_at) VALUES (601, 20, 1, ?)",
            (bot.now_text(),),
        )
        conn.commit()
    finally:
        conn.close()

    order, err = bot.create_order(601, pid)
    assert err is None
    assert float(order["amount"]) == 80_000
    assert float(order["original_amount"]) == 80_000

    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="EXTRA10", discount_type="percent", discount_value=10
    )
    res = discounts.reserve_discount_for_order(
        bot.get_db,
        order_id=int(order["id"]),
        telegram_id=601,
        product_id=pid,
        code="EXTRA10",
        original_amount=float(order["amount"]),
    )
    assert res.valid
    assert res.discount_amount == 8_000
    assert res.final_amount == 72_000


def test_batch_generation_toggle_and_safe_delete(fresh_db):
    created, err = discounts.create_discount_codes_batch(
        bot.get_db, bot.now_text, count=5, prefix="YALDA", discount_type="percent", discount_value=15,
        usage_limit_total=1, usage_limit_per_user=1
    )
    assert err is None
    assert len(created) == 5
    assert all(c["code"].startswith("YALDA-") for c in created)

    cid = created[0]["id"]
    assert discounts.toggle_discount_code(bot.get_db, bot.now_text, cid) is False
    assert discounts.toggle_discount_code(bot.get_db, bot.now_text, cid) is True

    ok, msg = discounts.delete_discount_code(bot.get_db, cid)
    assert ok and "حذف شد" in msg

    _create_user(701, balance=200_000)
    pid = _create_product("پلن حذف", price=100_000)
    oid = _create_order_row(701, pid, amount=100_000)
    used_code = created[1]["code"]
    assert discounts.reserve_discount_for_order(
        bot.get_db, order_id=oid, telegram_id=701, product_id=pid, code=used_code, original_amount=100_000
    ).valid
    assert bot.pay_order_with_wallet(oid)["success"]

    ok2, msg2 = discounts.delete_discount_code(bot.get_db, created[1]["id"])
    assert ok2 and "غیرفعال شد" in msg2
    conn = bot.get_db()
    try:
        row = conn.execute("SELECT active FROM discount_codes WHERE id = ?", (created[1]["id"],)).fetchone()
    finally:
        conn.close()
    assert row is not None and row["active"] == 0


# ── Telegram discount handlers ───────────────────────────────────────────────


def test_telegram_apply_and_remove_discount_flow(fresh_db, monkeypatch):
    _create_user(801, balance=200_000, username="tguser")
    pid = _create_panel_product("پلن تلگرام", price=100_000)
    discounts.create_discount_code(
        bot.get_db, bot.now_text, code="TG30", discount_type="percent", discount_value=30
    )
    order, err = bot.create_order(801, pid)
    assert err is None
    oid = int(order["id"])

    state_data = {}

    class FakeState:
        async def set_state(self, s):
            state_data["state"] = s

        async def update_data(self, **kw):
            state_data.update(kw)

        async def get_data(self):
            return dict(state_data)

        async def clear(self):
            state_data.clear()

    # Bypass channel check
    async def _ok_channels(_uid):
        return SimpleNamespace(passed=True, missing_channels=[])

    monkeypatch.setattr(bot, "check_user_required_channels", _ok_channels)

    sent_messages = []

    class FakeMsg:
        def __init__(self, text="", from_user=None):
            self.text = text
            self.from_user = from_user

        async def answer(self, text, **kwargs):
            sent_messages.append((text, kwargs))

    actor = SimpleNamespace(id=801, username="tguser", first_name="Ali")
    cb = SimpleNamespace(
        data=f"apply_discount:{oid}",
        from_user=actor,
        message=FakeMsg(from_user=actor),
        answer=AsyncMock(),
    )
    asyncio.run(bot.apply_discount_callback(cb, FakeState()))
    assert state_data.get("discount_order_id") == oid
    assert "کد تخفیف" in sent_messages[-1][0]

    # Submit code
    asyncio.run(bot.receive_discount_code(FakeMsg(text="tg30", from_user=actor), FakeState()))
    assert "TG30" in sent_messages[-1][0]
    assert "70,000" in sent_messages[-1][0] or "۷۰٬۰۰۰" in sent_messages[-1][0]

    # Remove discount
    cb_rem = SimpleNamespace(
        data=f"remove_discount:{oid}",
        from_user=actor,
        message=FakeMsg(from_user=actor),
        answer=AsyncMock(),
    )
    asyncio.run(bot.remove_discount_callback(cb_rem))
    refreshed = bot.get_order(oid)
    assert float(refreshed["amount"]) == 100_000
    assert refreshed["discount_code"] is None


# ── Admin Web Panel routes ───────────────────────────────────────────────────


def test_web_panel_discounts_crud_and_csv(fresh_db):
    client = TestClient(bot.app)
    r_login = client.post("/admin/login", data={"password": "testpass"}, follow_redirects=False)
    assert r_login.status_code in (302, 303)
    sess_token = client.cookies.get(bot.WEB_SESSION_COOKIE)
    csrf_token = bot.WEB_SESSIONS[sess_token]["csrf"]
    csrf_headers = {"X-CSRF-Token": csrf_token}

    r_page = client.get("/admin?section=discounts")
    assert r_page.status_code == 200
    assert "کد تخفیف" in r_page.text

    r_new = client.post(
        "/admin/discounts/create",
        data={
            "mode": "single",
            "code": "WEB20",
            "discount_type": "percent",
            "discount_value": "20",
            "max_discount_amount": "25000",
            "usage_limit_total": "10",
            "usage_limit_per_user": "2",
            "min_order_amount": "50000",
            "active": "1",
            "note": "تست وب‌پنل",
        },
        headers=csrf_headers,
        follow_redirects=False,
    )
    assert r_new.status_code == 303

    r_batch = client.post(
        "/admin/discounts/create",
        data={
            "mode": "batch",
            "batch_count": "3",
            "prefix": "BATCH",
            "discount_type": "fixed",
            "discount_value": "10000",
            "active": "1",
        },
        headers=csrf_headers,
        follow_redirects=False,
    )
    assert r_batch.status_code == 303

    r_list = client.get("/admin?section=discounts&q=WEB20")
    assert r_list.status_code == 200
    assert "WEB20" in r_list.text

    r_csv = client.get("/admin/discounts/export")
    assert r_csv.status_code == 200
    assert "text/csv" in r_csv.headers.get("content-type", "")
    body = r_csv.content.decode("utf-8-sig")
    assert "WEB20" in body
    assert "BATCH-" in body

    codes = discounts.list_discount_codes(bot.get_db, search="WEB20")
    assert len(codes) == 1
    cid = codes[0]["id"]
    assert client.post(f"/admin/discounts/{cid}/toggle", headers=csrf_headers, follow_redirects=False).status_code == 303
    assert discounts.list_discount_codes(bot.get_db, search="WEB20")[0]["active"] == 0
    assert client.post(f"/admin/discounts/{cid}/delete", headers=csrf_headers, follow_redirects=False).status_code == 303
    assert len(discounts.list_discount_codes(bot.get_db, search="WEB20")) == 0
