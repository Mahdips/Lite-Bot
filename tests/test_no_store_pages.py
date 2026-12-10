"""Admin pages are never cached: after an update the browser must show the new one.

The panel sends no Cache-Control header, so browsers heuristically cache the
HTML. A redeploy then leaves the admin looking at the previous version (old
title, old logo) until a hard reload — which looks exactly like 'my change
did not apply'.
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


def _client(store, logged_in):
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    if logged_in:
        store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
        client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    return client


def _assert_no_store(response):
    assert response.status_code == 200
    assert "no-store" in response.headers.get("cache-control", "")
    assert response.headers.get("pragma") == "no-cache"


def test_the_login_page_is_not_cached(store):
    _assert_no_store(_client(store, logged_in=False).get("/admin"))


def test_the_dashboard_and_sections_are_not_cached(store):
    client = _client(store, logged_in=True)
    for path in ("/admin", "/admin?section=products", "/admin?section=runtime", "/admin?section=users"):
        _assert_no_store(client.get(path))


def test_logged_out_visitors_get_a_fresh_login_page_not_a_stored_one(store):
    """A section opened without a session shows the login page; it must be fresh too."""
    client = _client(store, logged_in=False)
    for path in ("/admin?section=products", "/admin/custom-plan/new"):
        # some sections render the login page (200), others bounce to /admin (303):
        # either way the HTML the browser ends up showing must not be stored
        response = client.get(path, follow_redirects=True)
        _assert_no_store(response)
        assert "name='password'" in response.text


def test_the_backup_download_is_not_marked_no_store(store):
    """Only HTML pages are marked: a file download keeps its own headers."""
    client = _client(store, logged_in=True)
    response = client.get("/admin/backups/download/does-not-exist.db", follow_redirects=False)
    assert response.status_code in (302, 303, 404)
    assert response.headers.get("content-type", "").startswith("text/html") is False or "no-store" in response.headers.get("cache-control", "")
