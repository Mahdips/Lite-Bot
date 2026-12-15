"""The panel edit form must let the admin see and edit the subscription link
for BOTH panel types.

Reported on Railway: after adding a PasarGuard panel the sub link could not be
entered and the panel could not be edited afterwards. Root cause: the edit
form wrapped the subscription field in `{% if p['panel_type'] != 'pasarguard'
%}` so a PasarGuard panel rendered without it, and the save path silently
stored None over the old value.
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


def _client(store):
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    csrf = store._get_csrf_token(type("Req", (), {"cookies": {store.WEB_SESSION_COOKIE: "s"}})())
    client.headers.update({"X-CSRF-Token": csrf})
    return client


def _panel(store, kind):
    if kind == "pasarguard":
        return store.create_xui_panel("PG", "https://pg.example.com:2087", "pg_key_" + "a" * 36, None, panel_type="pasarguard")
    return store.create_xui_panel("XUI", "https://xui.example.com", "tok123456789", "https://sub.example.com/sub/{sub_id}")


def test_the_edit_form_shows_the_sub_link_for_a_pasarguard_panel(store):
    panel_id = _panel(store, "pasarguard")
    page = _client(store).get(f"/admin/panel/{panel_id}/edit").text
    assert "name='subscription_url'" in page
    # and it is NOT required: a PasarGuard sub is optional
    i = page.find("name='subscription_url'")
    assert "required" not in page[i - 40:i + 120]


def test_the_edit_form_shows_the_saved_sub_value(store):
    panel_id = store.create_xui_panel("PG", "https://pg.example.com:2087", "pg_key_" + "a" * 36, None, panel_type="pasarguard")
    connection = store.get_db()
    connection.execute("UPDATE xui_panels SET subscription_url=? WHERE id=?", ("https://old.example.com/{sub_id}", panel_id))
    connection.commit(); connection.close()
    page = _client(store).get(f"/admin/panel/{panel_id}/edit").text
    assert "https://old.example.com/{sub_id}" in page


def test_editing_a_pasarguard_panel_adds_the_sub_link(store):
    panel_id = _panel(store, "pasarguard")
    client = _client(store)
    edit = client.get(f"/admin/panel/{panel_id}/edit").text
    data = {name: value for name, value in re.findall(r"name='([a-z_]+)'[^>]*value='([^']*)'", edit)}
    data.update({"name": "PG", "base_url": "https://pg.example.com:2087", "subscription_url": "https://new.example.com/{sub_id}", "active": "1"})
    response = client.post(f"/admin/panel/{panel_id}/edit", data=data, follow_redirects=False)
    assert response.status_code == 303
    connection = store.get_db()
    row = connection.execute("SELECT subscription_url FROM xui_panels WHERE id=?", (panel_id,)).fetchone()
    connection.close()
    assert row["subscription_url"] == "https://new.example.com/{sub_id}"


def test_saving_a_pasarguard_panel_with_an_empty_sub_keeps_it_empty_not_crashing(store):
    panel_id = _panel(store, "pasarguard")
    client = _client(store)
    data = {"name": "PG", "base_url": "https://pg.example.com:2087", "subscription_url": "", "active": "1"}
    response = client.post(f"/admin/panel/{panel_id}/edit", data=data, follow_redirects=False)
    assert response.status_code == 303


def test_the_xui_edit_form_keeps_its_required_sub(store):
    panel_id = _panel(store, "xui")
    page = _client(store).get(f"/admin/panel/{panel_id}/edit").text
    i = page.find("name='subscription_url'")
    assert i != -1 and "required" in page[i - 40:i + 120]
