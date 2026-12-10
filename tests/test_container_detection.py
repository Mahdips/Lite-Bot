"""On Railway the bot must know it is on a container platform.

Detection used to be 'no /etc/systemd/system directory'. The python:3.12-slim
image (Debian based) HAS that directory, so on Railway the bot believed it was
a systemd server: the service buttons and 'delete bot service' showed up, and
backup upload, backup restore, restart-after-config and delete all shelled out
to `sudo`, which does not exist there -> Internal Server Error.
"""
import importlib
import sys


def _load(monkeypatch, tmp_path, **env):
    for key in ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID", "RAILWAY_PUBLIC_DOMAIN", "RAILWAY_STATIC_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("WEB_ONLY", "1")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    sys.modules.pop("bot", None)
    module = importlib.import_module("bot")
    module.init_database()
    return module


def test_a_plain_linux_server_is_not_a_container_platform(tmp_path, monkeypatch):
    """The default here (this machine has systemd) must stay a server."""
    module = _load(monkeypatch, tmp_path)
    assert module.IS_CONTAINER_PLATFORM is False
    sys.modules.pop("bot", None)


def test_railway_is_detected_by_its_own_variables(tmp_path, monkeypatch):
    for key in ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID", "RAILWAY_PUBLIC_DOMAIN", "RAILWAY_STATIC_URL"):
        module = _load(monkeypatch, tmp_path, **{key: "x"})
        assert module.IS_CONTAINER_PLATFORM is True, key
        sys.modules.pop("bot", None)


def test_a_directory_alone_does_not_make_a_container(tmp_path, monkeypatch):
    """python:3.12-slim ships /etc/systemd/system: the old check would have
    said 'not a container' there. Detection must come from Railway's variables."""
    module = _load(monkeypatch, tmp_path, RAILWAY_PROJECT_ID="p")
    assert module.IS_CONTAINER_PLATFORM is True
    sys.modules.pop("bot", None)
