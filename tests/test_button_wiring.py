"""Every callback button must be wired to the handler that matches it, and
each handler must be callable the way aiogram calls it.

Reported from the live Railway bot: pressing a fixed product did nothing,
and card-to-card was broken. Cause: two decorators sat on the wrong
functions, so aiogram called handlers whose signatures did not fit.

No test covered decorator -> function wiring: the tests call the functions
directly, which works whatever decorator sits on top. This file reads the
source the way Python runs it: the decorator line(s) directly above each
handler decide what aiogram calls.
"""
import ast
import asyncio
import importlib
import pathlib
import sys
import types

import pytest


@pytest.fixture(scope="module")
def wiring():
    """Map: callback prefix (e.g. 'buy:') -> names of the handlers under it.

    Read from the source the way Python runs it: the decorator directly above
    a function decides which updates aiogram hands to it. Filters like
    F.data.startswith("x") and F.data == "x" both map to the key "x".
    """
    source = pathlib.Path(importlib.import_module("bot").__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    routes = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            if ast.unparse(decorator.func) != "dp.callback_query":
                continue
            text = ast.unparse(decorator)
            keys = []
            for call in ast.walk(decorator):
                if not isinstance(call, ast.Call):
                    continue
                attr = ast.unparse(call.func)
                if attr.endswith(".startswith") or attr.endswith(".contains"):
                    keys.append(call.args[0].value)
                elif attr == "F.data" and call.args:
                    keys.append("==" + call.args[0].value)
            key = keys[0] if keys else "(no filter)"
            routes.setdefault(key, []).append(node.name)
    return routes


def _handler_names(store, routes_key):
    return routes.get(routes_key)


def test_buy_button_is_wired_to_the_buy_callback(wiring):
    assert wiring.get("buy:") == ["buy_product_callback"], wiring.get("buy:")


def test_card_button_is_wired_to_the_card_callback(wiring):
    assert wiring.get("pay_card:") == ["pay_card_callback"], wiring.get("pay_card:")


def test_gateway_button_is_wired_to_the_gateway_callback(wiring):
    assert wiring.get("pay_gateway:") == ["_dispatch_pay_gateway"], wiring.get("pay_gateway:")


def test_wallet_button_is_wired_to_the_wallet_callback(wiring):
    assert wiring.get("pay_wallet:") == ["pay_wallet_callback"], wiring.get("pay_wallet:")


def test_the_helpers_are_not_registered_as_handlers(wiring):
    """buy_product_by_id(message, product) is a helper, not a handler; if it
    is ever decorated again, every product click dies with a TypeError."""
    registered = {name for names in wiring.values() for name in names}
    assert "buy_product_by_id" not in registered
    assert "pay_card_callback" in registered


def _shop(store):
    panel_id = store.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    return store.create_category("VIP", panel_id, [1])


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("WEB_ONLY", "1")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    monkeypatch.setenv("CARD_NUMBER", "6037999999999999")
    monkeypatch.setenv("CARD_OWNER", "Ali")
    sys.modules.pop("bot", None)
    module = importlib.import_module("bot")
    module.init_database()
    yield module
    sys.modules.pop("bot", None)


def test_pressing_buy_opens_the_payment_step_with_the_card_button(store):
    category_id = _shop(store)
    product_id = store.create_product("۱ ماهه", 30, 10, 50000, category_id)
    store.save_user(types.SimpleNamespace(id=7, username="u", first_name="U"))
    sent = []

    class FakeMessage:
        chat = types.SimpleNamespace(id=7)
        from_user = types.SimpleNamespace(id=7, username="u", first_name="U")

        async def answer(self, text, **kwargs):
            sent.append((text, kwargs))

    class FakeCallback:
        data = f"buy:{product_id}"
        id = "cb1"
        message = FakeMessage()
        from_user = types.SimpleNamespace(id=7, username="u", first_name="U")

        async def answer(self, *args, **kwargs):
            sent.append(("callback-answer", kwargs))

    asyncio.run(store.buy_product_callback(FakeCallback()))
    texts = [t for t, _ in sent if isinstance(t, str)]
    assert any("روش پرداخت" in t for t in texts), texts
    keyboard = next(k["reply_markup"] for _, k in sent if "reply_markup" in k)
    buttons = [b.text for row in keyboard.inline_keyboard for b in row]
    assert any("کارت" in b for b in buttons), buttons


def test_pressing_card_shows_the_card_number(store):
    category_id = _shop(store)
    product_id = store.create_product("۱ ماهه", 30, 10, 50000, category_id)
    order, error = store.create_order(7, product_id)
    assert error is None
    store.save_user(types.SimpleNamespace(id=7, username="u", first_name="U"))
    sent = []

    class FakeMessage:
        chat = types.SimpleNamespace(id=7)
        from_user = types.SimpleNamespace(id=7, username="u", first_name="U")

        async def answer(self, text, **kwargs):
            sent.append((text, kwargs))

    class FakeCallback:
        data = f"pay_card:{order['id']}"
        id = "cb2"
        message = FakeMessage()
        from_user = types.SimpleNamespace(id=7, username="u", first_name="U")

        async def answer(self, *args, **kwargs):
            sent.append(("callback-answer", kwargs))

    asyncio.run(store.pay_card_callback(FakeCallback()))
    texts = [t for t, _ in sent if isinstance(t, str)]
    assert any("6037" in t for t in texts), texts
    assert not any("به‌زودی" in t for t in texts), texts
