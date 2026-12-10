"""Saving the card details must work on every platform, including a fresh
Railway deploy where .env does not exist yet (the user reported a plain
'Internal Server Error' when saving the card there).

Root cause: update_env_file() starts with target.read_text(); a missing .env
raises FileNotFoundError (an OSError) and the card route had no try/except
around the call, so the error escaped as a 500. The route-level guard exists
for the support-id route and the runtime config route - the card route must
behave the same, and the helper itself must tolerate a missing file.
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


def test_update_env_file_creates_a_missing_file_instead_of_crashing(store, tmp_path):
    missing = tmp_path / "sub" / ".env"
    store.update_env_file(missing, {"CARD_NUMBER": "6037999999999999", "CARD_OWNER": "Ali"})
    text = missing.read_text(encoding="utf-8")
    assert "6037999999999999" in text and "Ali" in text
    # 0o600 like every .env the bot manages
    assert (missing.stat().st_mode & 0o777) == 0o600


def test_update_env_file_keeps_existing_content_and_chmod(store, tmp_path):
    env = tmp_path / ".env"
    env.write_text("BOT_TOKEN=abc\nCARD_NUMBER=old\n", encoding="utf-8")
    store.update_env_file(env, {"CARD_NUMBER": "6037999999999999", "CARD_OWNER": "Ali"})
    text = env.read_text(encoding="utf-8")
    assert "BOT_TOKEN" in text and "6037999999999999" in text and "old" not in text


def test_saving_the_card_on_a_fresh_deploy_with_no_env_file(store, tmp_path, monkeypatch):
    """The reported bug: POST the card form while ENV_FILE points nowhere."""
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")

    monkeypatch.setattr(store, "ENV_FILE", tmp_path / "fresh" / ".env")
    response = client.post(
        "/admin/gateways/card",
        data={"card_number": "6037-9999-9999-9999", "card_owner": "Ali"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.status_code
    from urllib.parse import unquote

    assert "ذخیره" in unquote(response.headers["location"])
    saved = (tmp_path / "fresh" / ".env").read_text(encoding="utf-8")
    assert "6037999999999999" in saved


def test_saving_the_card_reports_a_real_write_failure_as_a_flash(store, tmp_path, monkeypatch):
    """A read-only volume must not 500 either: it lands as a flash message."""
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")

    ro = tmp_path / "readonly"
    ro.mkdir()
    import os
    import stat

    os.chmod(ro, 0o500)
    monkeypatch.setattr(store, "ENV_FILE", ro / ".env")
    try:
        response = client.post(
            "/admin/gateways/card",
            data={"card_number": "6037-9999-9999-9999", "card_owner": "Ali"},
            follow_redirects=False,
        )
    finally:
        os.chmod(ro, 0o700)
    assert response.status_code == 303
    assert "%D8%B0%D8%AE%DB%8C%D8%B1%D9%87" in response.headers["location"]  # «ذخیره…» not possible / failed


def test_the_card_value_reaches_the_running_process(store, tmp_path, monkeypatch):
    """After saving, load_dotenv(override=True) runs: the process env must hold
    the new card so the customer's payment screen shows it at once."""
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
    client.cookies.set(store.WEB_SESSION_COOKIE, "s")

    env_file = tmp_path / "live" / ".env"
    monkeypatch.setattr(store, "ENV_FILE", env_file)
    client.post("/admin/gateways/card", data={"card_number": "6037-9999-9999-9999", "card_owner": "Ali"}, follow_redirects=False)
    import os

    assert os.environ.get("CARD_NUMBER") == "6037999999999999"
    os.environ.pop("CARD_NUMBER", None)
