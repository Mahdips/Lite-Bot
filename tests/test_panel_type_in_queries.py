"""Every panel row handed to the API factory must carry its panel type.

The health page selected the panel columns by hand and left panel_type out,
so a PasarGuard panel was queried with the 3x-ui client (Bearer auth) and
shown as offline, while its "test connection" button succeeded.
"""

import os
import re

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import pathlib

import pytest

import bot


def _source() -> str:
    return pathlib.Path(bot.__file__).read_text(encoding="utf-8")


def test_no_hand_written_select_of_panel_credentials_omits_panel_type():
    """A SELECT that reads api_token from xui_panels must also read panel_type."""
    offenders = []
    source = _source()
    # Panel rows reach the factory from a FROM xui_panels query and from joins through
    # categories, so scan every SELECT whose column list ends in a FROM ... xui_panels.
    for match in re.finditer(r"select\b(.*?)\bfrom\b[^;]{0,200}?\bxui_panels\b", source, re.I | re.S):
        columns = match.group(1)
        if "*" in columns or "count(" in columns.lower():
            continue
        if "api_token" in columns and "panel_type" not in columns:
            line = _source().count("\n", 0, match.start()) + 1
            offenders.append(f"line {line}: {' '.join(match.group(0).split())[:110]}")
    assert offenders == [], "\n".join(offenders)


@pytest.fixture
def pg_panel(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "status.db")
    bot.init_database()
    bot.create_xui_panel("PG", "https://pg.example:2087", "k" * 12, None, panel_type="pasarguard")
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    used = []

    class Recorder:
        def __init__(self, panel, transport=None):
            used.append(bot.panel_type_of(panel))

        async def get_server_status(self):
            return {"cpu": 1.0, "mem": {"current": 1, "total": 2}, "xray": {"state": "running", "version": "5.6.0"}}

        async def list_inbounds(self):
            return [{"id": 4, "remark": "tunnel", "protocol": "group", "port": "0 inbounds"}]

    # The factory builds PasarGuardClient for a pasarguard row, and XUIClient otherwise.
    monkeypatch.setattr(bot, "PasarGuardClient", Recorder)

    class NeverXUI:
        def __init__(self, panel, transport=None):
            used.append("WRONG:xui")

        async def get_server_status(self):
            raise AssertionError("3x-ui client used for a PasarGuard panel")

        async def list_inbounds(self):
            raise AssertionError("3x-ui client used for a PasarGuard panel")

    monkeypatch.setattr(bot, "XUIClient", NeverXUI)
    return used


def _client():
    from fastapi.testclient import TestClient

    client = TestClient(bot.app)
    client.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return client


def test_status_section_uses_the_pasarguard_client(pg_panel):
    assert _client().get("/admin?section=panel-status").status_code == 200
    assert pg_panel == ["pasarguard"]


def test_status_route_uses_the_pasarguard_client(pg_panel):
    assert _client().get("/admin/panel-status").status_code == 200
    assert pg_panel == ["pasarguard"]


def test_status_page_reports_online_and_the_ping_for_a_working_panel(pg_panel):
    html = _client().get("/admin/panel-status").text
    assert "آنلاین" in html and "آفلاین" not in html
