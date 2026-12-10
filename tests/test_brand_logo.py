"""The brand logo: shown in the panel chrome, the login page and the tab icon."""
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


def _client(store, logged_in=True):
    from fastapi.testclient import TestClient

    client = TestClient(store.app, raise_server_exceptions=False)
    if logged_in:
        store.WEB_SESSIONS["s"] = {"expires": store.time.time() + 999}
        client.cookies.set(store.WEB_SESSION_COOKIE, "s")
    return client


def test_the_logo_is_a_self_contained_image(store):
    assert store.BRAND_LOGO_URI.startswith("data:image/svg+xml;base64,")
    import base64

    svg = base64.b64decode(store.BRAND_LOGO_URI.split(",", 1)[1]).decode("utf-8")
    assert svg.lstrip().startswith("<svg") and "viewBox" in svg
    # no scripts, no external fetches (the xmlns namespace name is an identifier,
    # not a request): it renders under any policy and offline
    assert "<script" not in svg
    assert not re.search(r"(xlink:)?href=|@import|url\(\s*['\"]?(https?:|//|data:)|<image|<foreignObject", svg)


def test_the_panel_shows_the_logo_in_the_sidebar_and_the_mobile_bar(store):
    home = _client(store).get("/admin").text
    marks = re.findall(r'<img class="mark" src="(data:image/svg\+xml;base64,[^"]+)"', home)
    assert len(marks) == 2 and set(marks) == {store.BRAND_LOGO_URI}
    assert '<span class="mark">' not in home  # the old letter box is gone


def test_the_tab_has_a_favicon(store):
    client = _client(store, logged_in=False)
    assert "rel='icon' type='image/svg+xml' href='data:image/svg+xml;base64," in client.get("/admin").text
    assert 'rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,' in _client(store).get("/admin").text


def test_no_placeholder_ever_reaches_the_browser(store):
    client = _client(store, logged_in=False)
    assert "__LOGO__" not in client.get("/admin").text and "__BRAND__" not in client.get("/admin").text


def test_the_logo_file_in_the_repo_matches_what_the_panel_serves(store):
    """logo.svg is the editable source; the panel must serve that very picture."""
    import base64
    from pathlib import Path

    on_disk = (Path(store.__file__).parent / "logo.svg").read_text(encoding="utf-8").strip()
    embedded = base64.b64decode(store.BRAND_LOGO_URI.split(",", 1)[1]).decode("utf-8")
    assert embedded == on_disk
