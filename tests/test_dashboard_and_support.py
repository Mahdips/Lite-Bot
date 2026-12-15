"""Dashboard cards, sidebar cleanup, and support-by-id.

- The theme switch lives only at the top of the page (never in the sidebar).
- The dashboard gets a compact overview: a sales mini-chart (last 7 days of
  approved revenue) and panel/server health (testable with the same
  credentials the panels page uses).
- Telegram support: the button shows the support identity. When
  SUPPORT_USERNAME is empty, SUPPORT_ID (a numeric telegram id) is used
  instead and rendered as a t.me/<id> link; the admin sets both in the
  new 'پشتیبانی' settings block.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest

import bot


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "dash2.db")
    bot.init_database()
    bot.WEB_SESSIONS.clear()
    bot.WEB_SESSIONS["test-session"] = {"expires": bot.time.time() + 3600}
    if hasattr(bot.panel_server_status, "_cache"):
        bot.panel_server_status._cache = None
    bot._PANEL_STATUS_CACHE = None
    from fastapi.testclient import TestClient

    c = TestClient(bot.app)
    c.cookies.set(bot.WEB_SESSION_COOKIE, "test-session")
    return c


# --- sidebar must not carry a second theme switch ------------------------------------

def test_sidebar_has_no_theme_switch(client):
    html = client.get("/admin?section=dashboard").text
    nav = html[html.index('nav class="main-nav"'):html.index("</nav>")]
    assert "toggle-theme" not in nav


def test_topbar_still_has_the_switch(client):
    html = client.get("/admin?section=dashboard").text
    assert 'class="theme-switch"' in html


# --- dashboard: sales chart + server status -------------------------------------------

def test_dashboard_shows_sales_last_7_days(client):
    html = client.get("/admin?section=dashboard").text
    assert "فروش ۷ روز اخیر" in html


def test_sales_chart_counts_today_only_for_seed_data(client):
    """An approved order today -> the chart shows its day bar and the total."""
    panel_id = bot.create_xui_panel("P", "https://p.example", "tok123456789", "https://sub.example/{sub_id}")
    category_id = bot.create_category("c", panel_id, [1])
    product_id = bot.create_product("ماهانه داشبورد", 30, 10, 500000, category_id)
    connection = bot.get_db()
    try:
        connection.execute(
            "INSERT INTO orders (telegram_id, product_id, amount, status, created_at, expires_at) "
            "VALUES (9, ?, 500000, 'approved', ?, ?)",
            (product_id, bot.now_text(), bot.now_text()),
        )
        connection.commit()
    finally:
        connection.close()
    html = client.get("/admin?section=dashboard").text
    assert "فروش ۷ روز اخیر" in html
    assert "۵۰۰٬۰۰۰" in html or "500000" in html  # the week total


def test_dashboard_shows_panel_server_status(client):
    html = client.get("/admin?section=dashboard").text
    assert "وضعیت سرورها" in html


def test_server_status_lists_panels_with_their_type(client):
    panel_id = bot.create_xui_panel("آلمان ۱", "https://p.example", "tok123456789", "https://sub.example/{sub_id}", panel_type="pasarguard")
    html = client.get("/admin?section=dashboard").text
    assert "آلمان ۱" in html
    assert "پاسارگارد" in html  # Persian type badge


def test_server_status_shows_offline_for_a_dead_panel(client):
    """No panel server is reachable in tests; the card must say so honestly."""
    bot.create_xui_panel("مرده", "https://dead.invalid", "tok123456789", None)
    html = client.get("/admin?section=dashboard").text
    assert "قطع" in html or "offline" in html.lower()


# --- support identity ------------------------------------------------------------------

def test_support_id_env_is_read():
    assert hasattr(bot, "SUPPORT_ID")


def test_support_handler_shows_the_id_link(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "supid.db")
    bot.init_database()
    monkeypatch.setattr(bot, "main_keyboard", bot.get_main_keyboard())
    monkeypatch.setenv("SUPPORT_USERNAME", "")
    monkeypatch.setenv("SUPPORT_ID", "6680008324")
    message = type("M", (), {})()
    message.from_user = type("U", (), {"id": 7, "username": "u", "first_name": "U"})()
    message.text = "🆘 پشتیبانی"
    sent = []

    async def answer(text, **kwargs):
        sent.append((text, kwargs))

    message.answer = answer
    import asyncio
    asyncio.run(bot.support_handler(message))
    text, _ = sent[-1]
    assert 'href="https://t.me/6680008324"' in text
    assert "6680008324" in text


def test_support_settings_block_exists_in_web_panel(client):
    html = client.get("/admin?section=runtime").text
    assert "پشتیبانی" in html
    assert "SUPPORT_ID" in html


def test_support_id_save_roundtrip(client, tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("BOT_TOKEN='123456:TEST'\n", encoding="utf-8")
    monkeypatch.setattr(bot, "ENV_FILE", env_file)
    response = client.post(
        "/admin/runtime/config",
        data={"support_id": "6680008324", "support_username": "@mahdi_support"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    saved = env_file.read_text(encoding="utf-8")
    assert "6680008324" in saved
    assert "mahdi_support" in saved
    bot.load_dotenv(env_file, override=True)
    import os
    assert os.getenv("SUPPORT_ID") == "6680008324"


def test_support_id_rejects_garbage(client, tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("BOT_TOKEN='123456:TEST'\n", encoding="utf-8")
    monkeypatch.setattr(bot, "ENV_FILE", env_file)
    response = client.post(
        "/admin/runtime/config",
        data={"support_id": "not-a-number", "support_username": ""},
        follow_redirects=False,
    )
    from urllib.parse import unquote
    assert "عدد" in unquote(response.headers["location"].split("flash=")[1])
