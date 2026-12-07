"""The web process must work on a fresh database without the bot ever running.

WEB_ONLY=1 starts `uvicorn.run(app)` and never enters main(), which is where
init_database() used to be called. On a new install the web service then
answered 500 on every page.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import bot


def test_web_process_creates_the_schema_on_first_start(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "fresh.db")
    monkeypatch.setattr(bot, "WEB_ADMIN_PASSWORD", "pw-for-test", raising=False)
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "pw-for-test")
    from fastapi.testclient import TestClient

    with TestClient(bot.app) as client:  # running the context manager fires startup
        assert client.post("/admin/login", data={"password": "pw-for-test"}, follow_redirects=False).status_code == 303
        for section in ("dashboard", "panels", "products", "users", "runtime", "home"):
            assert client.get(f"/admin?section={section}").status_code == 200, section
    tables = {row[0] for row in bot.get_db().execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "xui_panels", "categories", "products", "orders"} <= tables


def test_groups_use_the_simple_endpoint_first_and_fall_back():
    import asyncio
    import httpx

    panel = {"base_url": "https://pg.example", "api_token": "k" * 12, "panel_type": "pasarguard"}
    seen = []

    def simple_ok(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"groups": [{"id": 4, "name": "A"}, {"id": 1, "name": "B"}], "total": 2})

    rows = asyncio.run(bot.PasarGuardClient(panel, transport=httpx.MockTransport(simple_ok)).list_inbounds())
    assert seen == ["/api/groups/simple"]
    assert rows == [{"id": 4, "remark": "A", "protocol": "group", "port": "0 inbounds"},
                    {"id": 1, "remark": "B", "protocol": "group", "port": "0 inbounds"}]

    def no_simple(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/simple"):
            return httpx.Response(404, json={"detail": "Not Found"})
        return httpx.Response(200, json={"groups": [{"id": 2, "name": "C", "is_disabled": "false", "inbound_tags": ["a", "b"]}]})

    seen.clear()
    rows = asyncio.run(bot.PasarGuardClient(panel, transport=httpx.MockTransport(no_simple)).list_inbounds())
    assert seen == ["/api/groups/simple", "/api/groups"]
    assert rows == [{"id": 2, "remark": "C", "protocol": "group", "port": "2 inbounds"}]


def test_group_disabled_flag_accepts_strings():
    import asyncio
    import httpx

    panel = {"base_url": "https://pg.example", "api_token": "k" * 12, "panel_type": "pasarguard"}

    def handler(request):
        return httpx.Response(200, json={"groups": [{"id": 1, "name": "on"}, {"id": 2, "name": "off", "is_disabled": "true"},
                                                    {"id": 3, "name": "off2", "is_disabled": True}]})

    rows = asyncio.run(bot.PasarGuardClient(panel, transport=httpx.MockTransport(handler)).list_inbounds())
    assert [row["id"] for row in rows] == [1]
