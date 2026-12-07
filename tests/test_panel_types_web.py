"""Panels of both types are created through one function, from Telegram and web.

The web form used to run its own INSERT and never stored panel_type, so a
PasarGuard panel added from the web panel was saved as 3x-ui.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest

import bot


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "panels.db")
    bot.init_database()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    return tmp_path


def _client():
    from fastapi.testclient import TestClient

    client = TestClient(bot.app)
    client.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return client


def test_create_panel_stores_type_and_normalises_the_url(db):
    assert bot.create_xui_panel("pg", "https://pg.example///panel/", "k" * 12, None, panel_type="pasarguard") == 1
    row = bot.get_xui_panel(1)
    assert row["panel_type"] == "pasarguard" and row["base_url"] == "https://pg.example" and row["subscription_url"] is None
    bot.create_xui_panel("x", "https://x.example", "k" * 12, "https://sub.example/sub/{sub_id}")
    assert bot.get_xui_panel(2)["panel_type"] == "xui"


def test_create_panel_rejects_an_unknown_type(db):
    with pytest.raises(ValueError):
        bot.create_xui_panel("bad", "https://x.example", "k" * 12, None, panel_type="marzban")
    assert bot.get_all_xui_panels() == []


def test_web_form_saves_a_pasarguard_panel_without_a_subscription_url(db):
    response = _client().post("/admin/panel/new", data={
        "panel_type": "pasarguard", "name": "PG", "base_url": "https://portal.example:2087",
        "subscription_url": "", "api_token": "pg_key_00000000-0000-4000-8000-000000000000",
    }, follow_redirects=False)
    assert response.status_code == 303
    row = bot.get_xui_panel(1)
    assert (row["panel_type"], row["name"], row["base_url"]) == ("pasarguard", "PG", "https://portal.example:2087")
    assert row["subscription_url"] is None


def test_web_form_still_requires_a_subscription_url_for_3xui(db):
    response = _client().post("/admin/panel/new", data={
        "panel_type": "xui", "name": "X", "base_url": "https://x.example/panel",
        "subscription_url": "", "api_token": "token12345",
    })
    assert response.status_code == 200 and bot.get_all_xui_panels() == []
    assert "لینک Subscription" in response.text


def test_web_form_rejects_an_unknown_panel_type(db):
    response = _client().post("/admin/panel/new", data={
        "panel_type": "other", "name": "O", "base_url": "https://o.example", "subscription_url": "", "api_token": "token12345",
    })
    assert response.status_code == 200 and bot.get_all_xui_panels() == []


def test_add_panel_form_offers_the_type_and_explains_each(db):
    html = _client().get("/admin/panel/new").text
    assert "name='panel_type'" in html
    assert "value='xui'" in html and "value='pasarguard'" in html
    assert "3x-ui" in html and "PasarGuard" in html
    assert "pg_key_" in html  # tells the admin what a PasarGuard key looks like


def test_panels_list_shows_the_type_of_each_panel(db):
    bot.create_xui_panel("pg", "https://pg.example", "k" * 12, None, panel_type="pasarguard")
    bot.create_xui_panel("x", "https://x.example", "k" * 12, "https://sub.example/sub/a")
    html = _client().get("/admin?section=panels").text
    assert "PasarGuard" in html and "3x-ui" in html


def test_edit_form_does_not_force_a_subscription_url_for_pasarguard(db):
    bot.create_xui_panel("pg", "https://pg.example", "k" * 12, None, panel_type="pasarguard")
    response = _client().post("/admin/panel/1/edit", data={
        "name": "pg2", "base_url": "https://pg.example", "subscription_url": "", "api_token": "", "active": "1",
    }, follow_redirects=False)
    assert response.status_code == 303
    row = bot.get_xui_panel(1)
    assert (row["name"], row["api_token"], row["panel_type"]) == ("pg2", "k" * 12, "pasarguard")


def test_connection_test_message_names_groups_for_pasarguard(db, monkeypatch):
    bot.create_xui_panel("pg", "https://pg.example", "k" * 12, None, panel_type="pasarguard")

    class Fake:
        def __init__(self, panel, transport=None):
            pass

        async def list_inbounds(self):
            return [{"id": 4, "remark": "VIP", "protocol": "group", "port": "2 inbounds"}]

    monkeypatch.setattr(bot, "PasarGuardClient", Fake)
    html = _client().post("/admin/panel/1/test").text
    assert "گروه" in html and "inbound" not in html
