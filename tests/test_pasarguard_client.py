"""PasarGuard panel client and the panel factory for Lite.

Design notes (verified against PasarGuard/panel main @ 2b75db15cb00, v5.6.0,
by reading the source; see tests/test_pasarguard_client.py for the mocked
request/response contract):

* Auth is an API key sent as ``X-Api-Key``. ``Authorization: Bearer`` is NOT
  accepted for API keys on this panel, unlike 3x-ui.
* Users belong to *groups* (``group_ids``), never to inbounds directly. A
  category's ``inbound_ids`` column therefore stores group ids for this panel
  type; the rest of the bot treats them the same way.
* ``data_limit`` is bytes, ``0``/``None`` means unlimited. ``expire`` is a
  unix timestamp in seconds, ``0`` means never. Responses return ISO strings.
* Create returns 201, DELETE returns 204 with an empty body.
* Errors are ``{"detail": ...}`` with 400/401/403/404/409/422.
* "Start after first use" maps to ``status="on_hold"`` plus
  ``on_hold_expire_duration``; ``expire`` must not be sent with it.
"""

from typing import Any

import httpx
import pytest

import bot

PANEL = {"base_url": "https://pg.example", "api_token": "pg_key_1234", "panel_type": "pasarguard"}
GROUPS = {"groups": [{"id": 3, "name": "VIP", "inbound_tags": ["vless-in"], "is_disabled": False, "total_users": 0}], "total": 1}


def _client_with(handler, panel=None):
    return bot.PasarGuardClient(panel or PANEL, transport=httpx.MockTransport(handler))


def _run(coro):
    return bot.asyncio.run(coro)


def test_factory_picks_client_by_panel_type():
    assert isinstance(bot.panel_client({"panel_type": "xui", "base_url": "https://x", "api_token": "t" * 10}), bot.XUIClient)
    assert isinstance(bot.panel_client(dict(PANEL)), bot.PasarGuardClient)
    # Rows written before the panel_type column existed are 3x-ui.
    assert isinstance(bot.panel_client({"base_url": "https://x", "api_token": "t" * 10}), bot.XUIClient)


def test_auth_header_is_x_api_key_not_bearer():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers.get("x-api-key")
        seen["auth"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        return httpx.Response(200, json=GROUPS)

    _run(_client_with(handler).list_inbounds())
    assert seen["key"] == "pg_key_1234"
    assert seen["auth"] is None
    assert seen["url"] == "https://pg.example/api/groups/simple"


def test_list_inbounds_returns_groups_in_the_shared_shape():
    def handler(request):
        return httpx.Response(200, json=GROUPS)

    assert _run(_client_with(handler).list_inbounds()) == [{"id": 3, "remark": "VIP", "protocol": "group", "port": "1 inbounds"}]


def test_add_client_sends_bytes_seconds_and_group_ids():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = bot.json.loads(request.content)
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(201, json={"id": 9, "username": "tg_1", "status": "active", "data_limit": 10 * 1024**3,
                                         "used_traffic": 0, "expire": "2027-01-01T00:00:00", "group_ids": [3],
                                         "subscription_url": "https://sub.example/sub/TOK"})

    data = _run(_client_with(handler).add_client("tg_1", 10, 30, 1, [3]))
    assert seen["method"] == "POST" and seen["url"] == "https://pg.example/api/user"
    assert set(seen["body"]) == {"username", "status", "data_limit", "group_ids", "data_limit_reset_strategy", "expire"}
    assert seen["body"]["username"] == "tg_1" and seen["body"]["status"] == "active"
    assert seen["body"]["data_limit"] == 10 * 1024**3 and seen["body"]["group_ids"] == [3]
    assert seen["body"]["data_limit_reset_strategy"] == "no_reset"
    # 30 days from now in unix seconds (the panel input format). expire is an int, so it is
    # truncated to the second and can sit up to 1s *below* "now + 30d".
    assert -1 < seen["body"]["expire"] - bot.time.time() - 30 * 86400 < 5
    # The response is adapted so the shared provisioning code can read a sub id.
    assert bot.parse_xui_sub_id(data) == "TOK"


def test_add_client_start_after_first_use_uses_on_hold():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = bot.json.loads(request.content)
        return httpx.Response(201, json={"username": "tg_1", "subscription_url": "https://sub.example/sub/TOK"})

    _run(_client_with(handler).add_client("tg_1", 1, 2, 1, [3], start_after_first_use=True))
    body = seen["body"]
    assert body["status"] == "on_hold"
    assert body["on_hold_expire_duration"] == 2 * 86400
    assert "expire" not in body


def test_unlimited_and_never_expiring_are_zero():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = bot.json.loads(request.content)
        return httpx.Response(201, json={"username": "tg_1", "subscription_url": "https://sub.example/sub/TOK"})

    _run(_client_with(handler).add_client("tg_1", 0, 0, 1, [3]))
    assert seen["body"]["data_limit"] == 0 and seen["body"]["expire"] == 0


def test_get_client_returns_user_with_sub_id():
    def handler(request):
        return httpx.Response(200, json={"id": 9, "username": "tg_1", "status": "active", "used_traffic": 5,
                                         "data_limit": 100, "expire": None, "subscription_url": "https://sub.example/sub/TOK"})

    user = _run(_client_with(handler).get_client("tg_1"))
    assert user["subId"] == "TOK" and user["email"] == "tg_1"


def test_get_client_sub_id_uses_subscription_url():
    def handler(request):
        return httpx.Response(200, json={"username": "tg_1", "subscription_url": "https://sub.example/sub/abc-123"})

    assert _run(_client_with(handler).get_client_sub_id("tg_1")) == "abc-123"


def test_get_traffic_maps_fields_to_the_shared_shape():
    def handler(request):
        assert request.url.path == "/api/user/tg_1"
        return httpx.Response(200, json={"username": "tg_1", "status": "active", "used_traffic": 3 * 1024**3,
                                         "data_limit": 10 * 1024**3, "expire": "2030-01-01T00:00:00",
                                         "subscription_url": "https://sub.example/sub/TOK"})

    traffic = _run(_client_with(handler).get_traffic("tg_1"))
    assert traffic["up"] == 0 and traffic["down"] == 3 * 1024**3 and traffic["total"] == 10 * 1024**3
    assert traffic["enable"] is True and traffic["expiryTime"] > 0
    text = bot.format_traffic_status(traffic)
    assert "3.00 GB" in text and "7.00 GB باقی‌مانده از 10.00 GB" in text


def test_get_traffic_unlimited_and_disabled():
    def handler(request):
        return httpx.Response(200, json={"username": "tg_1", "status": "disabled", "used_traffic": 0, "data_limit": None,
                                         "expire": None, "subscription_url": "https://sub.example/sub/TOK"})

    traffic = _run(_client_with(handler).get_traffic("tg_1"))
    assert traffic["total"] == 0 and traffic["expiryTime"] == 0 and traffic["enable"] is False
    assert "نامحدود" in bot.format_traffic_status(traffic)


def test_delete_client_accepts_204_without_body():
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["url"] = str(request.url)
        return httpx.Response(204)

    _run(_client_with(handler).delete_client("tg_1"))
    assert seen == {"method": "DELETE", "url": "https://pg.example/api/user/tg_1"}


@pytest.mark.parametrize("status,detail,expected", [
    (401, "Could not validate credentials", "API Key یا نام کاربری پنل اشتباه است."),
    (403, "Permission denied: users.create", "Permission denied: users.create"),
    (404, "User not found", "کاربر در پنل پیدا نشد."),
    (404, "Not Found", "Not Found"),
    (404, "Group not found", "گروه انتخاب‌شده"),
    (404, None, "HTTP 404"),
    (422, {"group_ids": "you must select at least one group"}, "group_ids: you must select"),
    (409, "User already exists", "already exists"),
])
def test_errors_are_mapped_to_persian_messages(status, detail, expected):
    def handler(request):
        return httpx.Response(status, json={"detail": detail})

    with pytest.raises(bot.XUIError) as error:
        _run(_client_with(handler).get_client("tg_1"))
    assert expected in str(error.value)


def test_already_exists_keeps_the_english_marker_for_the_retry_loop():
    """provision_xui_subscription retries with a suffix when it sees this text."""

    def handler(request):
        return httpx.Response(409, json={"detail": "User already exists"})

    with pytest.raises(bot.XUIError, match="already exists"):
        _run(_client_with(handler).add_client("tg_1", 1, 1, 1, [3]))


def test_username_is_sanitised_and_padded_to_panel_rules():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"username": "x", "subscription_url": "https://sub.example/sub/T"})

    with pytest.raises(bot.XUIError):
        _run(_client_with(handler).add_client("a" * 200, 1, 1, 1, [3]))
    assert bot.pasarguard_username("علی 123!") == "123"
    assert bot.pasarguard_username("ab") == "ab_user"
    assert bot.pasarguard_username("ok_name-1.2@x") == "ok_name-1.2@x"
    assert bot.pasarguard_username("--") == "--_user"
    assert bot.pasarguard_username("") == "user_x"


def test_server_status_is_mapped_from_system_stats():
    def handler(request):
        assert request.url.path == "/api/system"
        return httpx.Response(200, json={"version": "5.6.0", "uptime_seconds": 3600, "mem_total": 8 * 1024**3,
                                         "mem_used": 2 * 1024**3, "disk_total": 100 * 1024**3, "disk_used": 25 * 1024**3,
                                         "cpu_cores": 4, "cpu_usage": 12.5, "total_user": 10, "online_users": 2})

    status = _run(_client_with(handler).get_server_status())
    assert status["cpu"] == 12.5 and status["mem"] == {"current": 2 * 1024**3, "total": 8 * 1024**3}
    assert status["xray"] == {"state": "running", "version": "5.6.0"}
    assert "5.6.0" in bot.format_server_status(status)


def test_connection_test_uses_the_cheap_admin_endpoint():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"username": "api", "role": {"is_owner": True}})

    me = _run(_client_with(handler).test_connection())
    assert calls == ["/api/admin"] and me["username"] == "api"


def test_get_links_and_sub_links_return_the_subscription_url():
    def handler(request):
        return httpx.Response(200, json={"username": "tg_1", "subscription_url": "https://sub.example/sub/TOK"})

    assert _run(_client_with(handler).get_links("tg_1")) == ["https://sub.example/sub/TOK"]
    assert _run(_client_with(handler).get_sub_links("TOK")) == ["https://sub.example/sub/TOK"]


def test_transport_errors_are_reported_as_panel_errors():
    def handler(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(bot.XUIError, match="اتصال به پنل"):
        _run(_client_with(handler).get_server_status())


def test_base_url_trailing_slash_and_panel_suffix_are_normalised():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"username": "api"})

    _run(_client_with(handler, dict(PANEL, base_url="https://pg.example///")).test_connection())
    assert seen["url"] == "https://pg.example/api/admin"
