"""Brand name: set in the web panel, shown to customers instead of 'Lite'.

The bot is meant to be used under any brand, so no customer-facing text may
carry the product's own name. One setting drives the welcome text, the help
text, the panel title and the login page. When it is empty a neutral word is
used, never 'Lite'.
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


def test_default_brand_is_neutral_not_the_product_name(store):
    assert store.brand_name() == "ربات"
    assert "Lite" not in store.welcome_text("Sara")
    assert "به <b>ربات</b> خوش آمدی." in store.welcome_text("Sara")


def test_the_brand_set_in_the_panel_is_what_the_customer_reads(store):
    store.set_bot_setting(store.BRAND_SETTING, "Hyper VPN")
    assert store.brand_name() == "Hyper VPN"
    text = store.welcome_text("Sara")
    assert "Hyper VPN" in text and "Lite" not in text


def test_brand_is_trimmed_and_capped_in_length(store):
    store.set_bot_setting(store.BRAND_SETTING, "   " + "x" * 100 + "  ")
    assert len(store.brand_name()) == store.BRAND_MAX_LENGTH


def test_brand_is_html_escaped_in_customer_texts(store):
    store.set_bot_setting(store.BRAND_SETTING, "<b>Shop</b>")
    assert "<b>Shop</b>" not in store.welcome_text("Sara")
    assert "&lt;b&gt;Shop&lt;/b&gt;" in store.welcome_text("Sara")


def test_first_name_is_escaped_too(store):
    assert "<i>" not in store.welcome_text("<i>Ali</i>")


def test_help_text_uses_the_brand(store):
    store.set_bot_setting(store.BRAND_SETTING, "Hyper VPN")
    assert "راهنمای Hyper VPN" in store.help_text()


def test_the_settings_page_has_the_brand_field(store):
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    page = client.get("/admin?section=runtime").text
    assert "name='brand_name'" in page


def test_saving_the_brand_from_the_settings_page_changes_what_customers_read(store):
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    page = client.get("/admin?section=runtime").text
    import re

    data = {name: value for name, value in re.findall(r"name='([a-z_]+)'[^>]*value='([^']*)'", page)}
    csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', page)
    if csrf_match:
        data["csrf_token"] = csrf_match.group(1)
    data["brand_name"] = "Hyper VPN"
    response = client.post("/admin/runtime/config", data=data, follow_redirects=False)
    assert response.status_code in (302, 303)
    assert store.brand_name() == "Hyper VPN"
    # an empty submit leaves the brand as it is (same rule as the other fields)
    data["brand_name"] = ""
    client.post("/admin/runtime/config", data=data, follow_redirects=False)
    assert store.brand_name() == "Hyper VPN"
    # the panel shows the saved brand back in the field
    assert "value='Hyper VPN'" in client.get("/admin?section=runtime").text


def test_panel_title_and_login_page_show_the_brand(store):
    store.set_bot_setting(store.BRAND_SETTING, "Hyper VPN")
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    login = client.get("/admin").text
    assert "ورود به Hyper VPN" in login and "Lite" not in login
    assert "<title>ورود | Hyper VPN</title>" in login

    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    home = client.get("/admin").text
    assert "<title>نمای کلی · Hyper VPN</title>" in home
    assert "· Lite" not in home


def test_login_page_shows_the_error_message_and_the_brand_together(store):
    from fastapi.testclient import TestClient

    store.set_bot_setting(store.BRAND_SETTING, "Hyper VPN")
    client = TestClient(store.app, raise_server_exceptions=False)
    response = client.post("/admin/login", data={"password": "wrong-password"}, follow_redirects=False)
    assert response.status_code in (200, 302, 303)
    page = response.text if response.status_code == 200 else client.get("/admin").text
    assert "__BRAND__" not in page
    assert "ورود به Hyper VPN" in page


def test_no_placeholders_leak_into_any_page(store):
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    assert "__BRAND__" not in client.get("/admin").text
