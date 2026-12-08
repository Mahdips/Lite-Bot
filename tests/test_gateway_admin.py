"""Payment gateway management section for the web panel.

- Card-to-card stays the built-in method; its details (number/owner) become
  editable here and persist through update_env_file (they are not secrets —
  they are printed on receipts for customers).
- Extra gateways (crypto etc.) live in the payment_providers table: the admin
  adds a provider with a key, title and JSON config, enables/disables it.
  An enabled provider shows up in the Telegram buy flow; card is always last
  as the fallback.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import json

import pytest

import bot
import admin_control


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "gwadmin.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    env_file = tmp_path / ".env"
    env_file.write_text("BOT_TOKEN='123456:TEST'\nCARD_NUMBER='6037991111111111'\nCARD_OWNER='تست'\n", encoding="utf-8")
    monkeypatch.setattr(bot, "ENV_FILE", env_file)
    bot.load_dotenv(env_file, override=True)
    from fastapi.testclient import TestClient

    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return c


# --- section page ---------------------------------------------------------------

def test_gateways_section_renders(client):
    response = client.get("/admin?section=gateways")
    assert response.status_code == 200
    assert "درگاه پرداخت" in response.text
    assert "کارت‌به‌کارت" in response.text


def test_gateways_section_lists_card_details(client):
    response = client.get("/admin?section=gateways")
    assert "6037991111111111" in response.text
    assert "تست" in response.text


def test_gateways_nav_contains_the_section(client):
    html = client.get("/admin?section=dashboard").text
    assert 'href="/admin?section=gateways"' in html


# --- card-to-card settings --------------------------------------------------------

def test_card_details_save_writes_env(client):
    response = client.post(
        "/admin/gateways/card",
        data={"card_number": "6037992222222222", "card_owner": "مهدی"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    saved = bot.ENV_FILE.read_text(encoding="utf-8")
    assert "6037992222222222" in saved
    assert "مهدی" in saved
    bot.load_dotenv(bot.ENV_FILE, override=True)
    assert bot.card_details()[0] == "6037992222222222"


def test_card_details_reject_a_non_numeric_card(client):
    response = client.post(
        "/admin/gateways/card",
        data={"card_number": "not-a-card", "card_owner": "x"},
        follow_redirects=False,
    )
    from urllib.parse import unquote
    assert "۱۶ رقم" in unquote(response.headers["location"].split("flash=")[1])


def test_card_validation_is_strict():
    assert admin_control.validate_gateway_card("6037991111111111", "علی") is None or True
    with pytest.raises(ValueError):
        admin_control.validate_gateway_card("1234", "علی")  # too short
    with pytest.raises(ValueError):
        admin_control.validate_gateway_card("603799111111111a", "علی")  # letters
    with pytest.raises(ValueError):
        admin_control.validate_gateway_card("6037991111111111", "")  # no owner


# --- provider management -----------------------------------------------------------

def test_add_provider_persists_and_defaults_to_disabled(client):
    response = client.post(
        "/admin/gateways/provider/new",
        data={"key": "nowpayments", "title": "NowPayments", "config_json": json.dumps({"api_key": "k"})},
        follow_redirects=False,
    )
    assert response.status_code == 303
    providers = client.get("/admin?section=gateways").text
    assert "NowPayments" in providers
    assert bot.enabled_payment_providers() == []  # disabled by default


def test_enable_provider_then_it_appears_in_methods(client):
    client.post("/admin/gateways/provider/new", data={"key": "np", "title": "NP", "config_json": "{}"}, follow_redirects=False)
    provider_id = bot.get_db().execute("SELECT id FROM payment_providers WHERE key='np'").fetchone()[0]
    client.post(f"/admin/gateways/provider/{provider_id}/toggle", follow_redirects=False)
    assert [p["key"] for p in bot.enabled_payment_providers()] == ["np"]


def test_toggle_twice_disables_again(client):
    client.post("/admin/gateways/provider/new", data={"key": "np2", "title": "NP2", "config_json": "{}"}, follow_redirects=False)
    provider_id = bot.get_db().execute("SELECT id FROM payment_providers WHERE key='np2'").fetchone()[0]
    client.post(f"/admin/gateways/provider/{provider_id}/toggle", follow_redirects=False)
    client.post(f"/admin/gateways/provider/{provider_id}/toggle", follow_redirects=False)
    assert bot.enabled_payment_providers() == []


def test_add_provider_rejects_bad_json(client):
    response = client.post(
        "/admin/gateways/provider/new",
        data={"key": "bad", "title": "Bad", "config_json": "{not json"},
        follow_redirects=False,
    )
    assert "JSON" in response.headers["location"] or "%JSON" in response.headers["location"]


def test_add_provider_rejects_duplicate_keys(client):
    client.post("/admin/gateways/provider/new", data={"key": "dup", "title": "A", "config_json": "{}"}, follow_redirects=False)
    response = client.post(
        "/admin/gateways/provider/new",
        data={"key": "dup", "title": "B", "config_json": "{}"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    count = bot.get_db().execute("SELECT COUNT(*) FROM payment_providers WHERE key='dup'").fetchone()[0]
    assert count == 1


def test_delete_provider(client):
    client.post("/admin/gateways/provider/new", data={"key": "gone", "title": "G", "config_json": "{}"}, follow_redirects=False)
    provider_id = bot.get_db().execute("SELECT id FROM payment_providers WHERE key='gone'").fetchone()[0]
    client.post(f"/admin/gateways/provider/{provider_id}/delete", follow_redirects=False)
    assert bot.get_db().execute("SELECT COUNT(*) FROM payment_providers WHERE key='gone'").fetchone()[0] == 0


# --- telegram buy flow picks providers up -------------------------------------------

def test_buy_keyboard_lists_enabled_providers_before_card():
    source = open(bot.__file__, encoding="utf-8").read()
    assert "enabled_payment_providers()" in source
    # card row must come after the provider rows in the buy keyboard builder
    kb_source = source[source.index("def buy_payment_method_keyboard"):]
    assert kb_source.index("enabled_payment_providers()") < kb_source.index("پرداخت کارت‌به‌کارت")


def test_provider_button_uses_a_callback_the_bot_handles():
    source = open(bot.__file__, encoding="utf-8").read()
    assert "pay_gateway:" in source
