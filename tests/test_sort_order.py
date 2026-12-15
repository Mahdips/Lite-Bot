"""Sort order: the admin decides where each product sits in the buy list.

The buy list used to be newest-first (ORDER BY products.id DESC), which gave
no control: the newest product jumped to the top on every save. Now every
product carries a sort_order number (smaller = higher in the list), editable
in the web panel on the create and edit forms and via a quick reposition
form on the products table. Equal numbers keep the old newest-first order as
a stable tiebreak. Custom plans always stay at the bottom.
"""
import importlib
import re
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


def _shop(store):
    panel_id = store.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    return store.create_category("VIP", panel_id, [1])


def _names(keyboard):
    import re as _re
    out = []
    for row in keyboard.inline_keyboard:
        for b in row:
            if b.callback_data.startswith(("noop", "custom_config")):
                continue
            text = _re.sub(r"[\u200e\u200f\u2066-\u2069]", "", b.text)
            text = text.split("|")[0].replace("🧩", "").strip()
            out.append(text)
    return out


# ---- data layer ---------------------------------------------------------------------

def test_products_carry_a_sort_order_and_default_to_100(store):
    category_id = _shop(store)
    first = store.create_product("اول", 30, 10, 50000, category_id)
    row = store.get_product(first)
    assert row["sort_order"] == 100


def test_set_product_sort_order_updates_it(store):
    category_id = _shop(store)
    product_id = store.create_product("اول", 30, 10, 50000, category_id)
    store.set_product_sort_order(product_id, 5)
    assert store.get_product(product_id)["sort_order"] == 5


def test_broken_values_are_rejected(store):
    with pytest.raises(ValueError):
        store.set_product_sort_order(1, "not-a-number")


# ---- the buy list order ---------------------------------------------------------------

def test_the_buy_list_follows_sort_order_not_creation_order(store):
    category_id = _shop(store)
    a = store.create_product("پلن آ", 30, 10, 50000, category_id)
    b = store.create_product("پلن ب", 30, 20, 80000, category_id)
    c = store.create_product("پلن ج", 30, 30, 100000, category_id)
    # created A, B, C: the old order was C, B, A (newest first)
    assert [n for n in _names(store.products_keyboard(user_id=1)) if "پلن" in n] == ["پلن ج", "پلن ب", "پلن آ"]
    # now pin B to the top: sort 5, others stay at 100
    store.set_product_sort_order(b, 5)
    assert [n for n in _names(store.products_keyboard(user_id=1)) if "پلن" in n] == ["پلن ب", "پلن ج", "پلن آ"]


def test_equal_sort_order_keeps_newest_first(store):
    category_id = _shop(store)
    store.create_product("قدیمی", 30, 10, 10000, category_id)
    store.create_product("جدید", 30, 10, 10000, category_id)
    assert _names(store.products_keyboard(user_id=1))[0] == "جدید"


def test_custom_plans_stay_at_the_bottom(store):
    category_id = _shop(store)
    plan = store.create_custom_plan("حجم دلخواه", category_id, 5, 100, 90, 5000, discount_percent=3)
    store.set_product_sort_order(plan, 1)  # even a tiny sort number does not lift a plan
    store.create_product("عادی", 30, 10, 50000, category_id)
    keyboard = store.products_keyboard(user_id=1)
    texts = [b.text for row in keyboard.inline_keyboard for b in row]
    plan_texts = [x for x in texts if x.startswith("🧩")]
    assert len(plan_texts) == 1  # the plan button exists exactly once
    product_index = texts.index("\u200f\u2067عادی\u2069 | \u2067۵۰٬۰۰۰ تومان\u2069")
    assert texts.index(plan_texts[0]) > product_index  # always after regular products


# ---- the web panel --------------------------------------------------------------------

def test_the_create_form_has_the_sort_field_and_saves_it(store):
    category_id = _shop(store)
    client = _client(store)
    page = client.get("/admin/product/new").text
    assert "name='sort_order'" in page
    client.post("/admin/product/new", data={"name": "ویژه", "duration_days": "30", "volume_gb": "10", "price": "50000", "category_id": str(category_id), "sort_order": "7"}, follow_redirects=False)
    connection = store.get_db()
    row = connection.execute("SELECT sort_order FROM products WHERE name='ویژه'").fetchone()
    connection.close()
    assert row["sort_order"] == 7


def test_the_edit_form_shows_and_saves_the_sort_field(store):
    category_id = _shop(store)
    product_id = store.create_product("عادی", 30, 10, 50000, category_id)
    client = _client(store)
    page = client.get(f"/admin/product/{product_id}/edit").text
    assert "name='sort_order'" in page
    client.post(f"/admin/product/{product_id}/edit", data=_edit_payload(page, {"sort_order": "3"}), follow_redirects=False)
    assert store.get_product(product_id)["sort_order"] == 3


def test_the_products_table_has_a_quick_reposition_form(store):
    category_id = _shop(store)
    product_id = store.create_product("عادی", 30, 10, 50000, category_id)
    client = _client(store)
    table = client.get("/admin?section=products").text
    assert f"/admin/product/{product_id}/sort" in table
    client.post(f"/admin/product/{product_id}/sort", data={"sort_order": "9"}, follow_redirects=False)
    assert store.get_product(product_id)["sort_order"] == 9


def _client(store):
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    csrf = store._get_csrf_token(type("Req", (), {"cookies": {store.WEB_SESSION_COOKIE: "s"}})())
    client.headers.update({"X-CSRF-Token": csrf})
    return client


def _edit_payload(page, overrides):
    data = {name: value for name, value in re.findall(r"name='([a-z_]+)'[^>]*value='([^']*)'", page)}
    data.update(overrides)
    # selects render options, not value=...: the category is a dropdown
    if "category_id" not in data:
        data["category_id"] = "1"
    return data
