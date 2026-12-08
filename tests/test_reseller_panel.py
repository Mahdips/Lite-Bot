"""Reseller panel: a Telegram button whose message the admin authors, plus
the support identity fix (live env read) and web-panel cleanup.

- '🏷 پنل نمایندگی' is a home-layout button. Pressing it shows an
  admin-authored text (default marketing copy) plus the support contact link.
- The message body is stored in the bot_settings table and edited in the web
  panel's runtime section.
- The Telegram support button reads SUPPORT_USERNAME/SUPPORT_ID live from the
  environment, so a web-panel edit applies without a restart (same pattern as
  card_details).
- The web 'نمایندگی' CRUD section is gone: the reseller feature is the
  Telegram button + editable message, not a discount table.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import pytest

import bot


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "rpanel.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    from fastapi.testclient import TestClient

    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return c


# --- telegram: the reseller panel button ---------------------------------------------

def _support_message(monkeypatch, username="", support_id=""):
    monkeypatch.setenv("SUPPORT_USERNAME", username)
    monkeypatch.setenv("SUPPORT_ID", support_id)
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    message.text = bot.HOME_BUTTONS["panel-reseller"]
    sent = []

    async def answer(text, **kwargs):
        sent.append(text)

    message.answer = answer
    return message, sent


def test_reseller_panel_button_exists():
    assert "panel-reseller" in bot.HOME_BUTTONS


def test_reseller_panel_shows_default_text_and_support_link(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "rp1.db")
    bot.init_database()
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    message, sent = _support_message(monkeypatch, support_id="6680008324")
    asyncio.run(bot.reseller_panel_handler(message))
    text = sent[-1]
    assert "پنل نمایندگی" in text
    assert 'href="https://t.me/6680008324"' in text


def test_reseller_panel_text_is_admin_editable(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "rp2.db")
    bot.init_database()
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    bot.set_bot_setting("reseller_panel_text", "پنل ویژه همکاری؛ سود ۳۰٪ برای تو.")
    message, sent = _support_message(monkeypatch, username="@mahdi_0203")
    asyncio.run(bot.reseller_panel_handler(message))
    text = sent[-1]
    assert "سود ۳۰٪" in text
    assert "href=" in text  # the support contact rides along


def test_reseller_panel_without_support_identity_still_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "rp3.db")
    bot.init_database()
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    message, sent = _support_message(monkeypatch)
    asyncio.run(bot.reseller_panel_handler(message))
    assert sent and "پنل نمایندگی" in sent[-1]


def test_home_layout_auto_includes_the_new_button(tmp_path):
    monkeypatch_note = None  # layout storage adds unseen HOME_BUTTONS keys itself
    assert "panel-reseller" in bot.get_home_layout()["order"] or any(
        "panel-reseller" in row for row in bot.home_layout_rows(bot.get_home_layout())
    )


# --- support identity: live env read ---------------------------------------------------

def test_support_identity_reads_the_env_live(monkeypatch):
    monkeypatch.setenv("SUPPORT_USERNAME", "@live_admin")
    assert bot.support_identity() == "@live_admin"
    monkeypatch.setenv("SUPPORT_USERNAME", "")
    monkeypatch.setenv("SUPPORT_ID", "12345")
    assert bot.support_identity() == "12345"


def test_support_handler_uses_live_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "sup.db")
    bot.init_database()
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    message.text = "🆘 پشتیبانی"
    sent = []

    async def answer(text, **kwargs):
        sent.append(text)

    message.answer = answer
    monkeypatch.setenv("SUPPORT_USERNAME", "@fresh_admin")
    asyncio.run(bot.support_handler(message))
    assert "fresh_admin" in sent[-1]


# --- web panel: edit the reseller message, no CRUD section ------------------------------

def test_runtime_section_has_the_reseller_text_editor(client):
    html = client.get("/admin?section=runtime").text
    assert "متن پنل نمایندگی" in html


def test_runtime_saves_the_reseller_text(client):
    response = client.post(
        "/admin/runtime/reseller-panel",
        data={"panel_text": "متن آزمایشی پنل نمایندگی."},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert bot.reseller_panel_text() == "متن آزمایشی پنل نمایندگی."


def test_every_dp_handler_is_an_async_function_taking_an_event():
    """A plain helper defined under @dp.message crashed real handlers (user
    reported: the support button answered nothing). Guards against repeats."""
    import ast as _ast
    tree = _ast.parse(open(bot.__file__, encoding="utf-8").read())
    problems = []
    for node in _ast.walk(tree):
        if not isinstance(node, _ast.FunctionDef) and not isinstance(node, _ast.AsyncFunctionDef):
            continue
        decorated = [d for d in node.decorator_list if isinstance(d, _ast.Call)
                     and isinstance(d.func, _ast.Attribute) and d.func.attr == "message"
                     and getattr(d.func.value, "id", "") == "dp"]
        if not decorated:
            continue
        if not isinstance(node, _ast.AsyncFunctionDef):
            problems.append(f"{node.name} is sync")
        args = [a.arg for a in node.args.args]
        if not any(a in args for a in ("message", "callback", "callback_query", "event")):
            problems.append(f"{node.name} takes no event arg")
    assert problems == [], problems


def test_web_nav_has_no_reseller_crud_section(client):
    html = client.get("/admin?section=dashboard").text
    assert 'section=resellers"' not in html
