"""The admin pages must survive ANY database shape: if a column the page needs
is missing (a deploy that skipped a migration step, a restored backup, an
old volume), the page adds it on the spot instead of a 500.

Reported on Railway: after the sort-order deploy, /admin?section=products
returned 'Internal Server Error' with KeyError: 'sort_order' — the volume's
database had been created before that column existed and the startup
migration had not applied (the except-swallowed ALTER), so the live table
lacked the column the template reads.
"""
import importlib
import sqlite3
import sys

import pytest


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("WEB_ONLY", "1")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    sys.modules.pop("bot", None)
    module = importlib.import_module("bot")
    module.init_database()
    yield module
    sys.modules.pop("bot", None)


def _client(store):
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    return client


def _drop_columns_like_a_legacy_volume(store):
    """SQLite has no DROP COLUMN in old versions and Railway's volume was created
    before these columns existed: rebuild the table without them, as if the
    migration had never run."""
    connection = store.get_db()
    rows = connection.execute("SELECT * FROM products").fetchall()
    columns = [r[1] for r in connection.execute("PRAGMA table_info(products)")]
    keep = [c for c in columns if c not in ("sort_order", "name_key")]
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("ALTER TABLE products RENAME TO products_legacy")
    connection.execute(
        "CREATE TABLE products ("
        + ", ".join(
            f"{c} {'INTEGER PRIMARY KEY' if c == 'id' else 'TEXT' if c in ('name', 'created_at') else 'REAL' if c in ('volume_gb', 'price') else 'INTEGER'}"
            for c in keep
        )
        + ")"
    )
    connection.execute(f"INSERT INTO products ({', '.join(keep)}) SELECT {', '.join(keep)} FROM products_legacy")
    connection.execute("DROP TABLE products_legacy")
    connection.commit()
    connection.close()
    return columns


def test_a_missing_column_is_added_on_demand_and_the_page_survives(store):
    category_id = _shop(store)
    store.create_product("۱ ماهه", 30, 10, 50000, category_id)
    _drop_columns_like_a_legacy_volume(store)

    # the products page heals the schema instead of 500-ing
    page = _client(store).get("/admin?section=products").text
    assert "Internal Server Error" not in page
    assert "۱ ماهه" in page
    connection = store.get_db()
    columns = [r[1] for r in connection.execute("PRAGMA table_info(products)")]
    row = dict(connection.execute("SELECT * FROM products").fetchone())
    connection.close()
    assert "sort_order" in columns and "name_key" in columns
    assert row["sort_order"] == 100 and row["name_key"]


def test_the_buy_list_survives_a_legacy_shape_too(store):
    category_id = _shop(store)
    store.create_product("۱ ماهه", 30, 10, 50000, category_id)
    _drop_columns_like_a_legacy_volume(store)
    keyboard = store.products_keyboard(user_id=1)
    assert any("۱ ماهه" in b.text for row in keyboard.inline_keyboard for b in row)


def _shop(store):
    panel_id = store.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    return store.create_category("VIP", panel_id, [1])
