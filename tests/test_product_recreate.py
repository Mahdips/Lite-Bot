"""Deleting a product must free its name for reuse.

The delete is a soft delete (active=0, category_id=NULL) and products.name is
UNIQUE, so after deleting 'X' the admin could never create a new 'X' — the
exact error reported ('a product with this name already exists'). Old orders
keep pointing at the soft-deleted row, so the row itself must survive; the
uniqueness must only bind LIVE products.
"""
import importlib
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


def _shop(store):
    panel_id = store.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    return store.create_category("VIP", panel_id, [1])


def test_a_deleted_product_frees_its_name(store):
    category_id = _shop(store)
    product_id = store.create_product("۱ ماهه", 30, 10, 50000, category_id)
    _client(store).post(f"/admin/product/{product_id}/delete", follow_redirects=False)
    # same name again must succeed now
    again = store.create_product("۱ ماهه", 60, 20, 80000, category_id)
    assert again


def test_old_orders_still_resolve_after_the_name_is_reused(store):
    category_id = _shop(store)
    product_id = store.create_product("۱ ماهه", 30, 10, 50000, category_id)
    _client(store).post(f"/admin/product/{product_id}/delete", follow_redirects=False)
    store.create_product("۱ ماهه", 60, 20, 80000, category_id)
    # the old row must still be there (orders reference it)
    connection = store.get_db()
    rows = connection.execute("SELECT id, active FROM products WHERE name='۱ ماهه' ORDER BY id").fetchall()
    connection.close()
    assert len(rows) == 2 and rows[0]["active"] == 0 and rows[1]["active"] == 1


def test_two_live_products_cannot_share_a_name(store):
    """create_product returns None (the route says 'already exists') — no crash."""
    category_id = _shop(store)
    store.create_product("۲ ماهه", 30, 10, 50000, category_id)
    assert store.create_product("۲ ماهه", 60, 20, 80000, category_id) is None
