"""Without a Railway volume every redeploy wipes the database. The panel
must say so, loudly, instead of letting the admin re-add panels and products
after each deploy and lose them again on the next one.

Detection: the database lives at DATABASE_FILE; on a container platform, the
directory holding it must be a real mount point. /proc/mounts lists those.
"""
import importlib
import sys

import pytest


def _load(monkeypatch, tmp_path, **env):
    monkeypatch.setenv("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    monkeypatch.setenv("ADMIN_IDS", "1")
    monkeypatch.setenv("WEB_ONLY", "1")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("DATABASE_FILE", str(tmp_path / "bot.db"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    sys.modules.pop("bot", None)
    module = importlib.import_module("bot")
    module.init_database()
    return module


def test_server_edition_never_warns_about_a_volume(tmp_path, monkeypatch):
    """No Railway variables -> a systemd server -> the warning does not apply."""
    for key in ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID", "RAILWAY_PUBLIC_DOMAIN"):
        monkeypatch.delenv(key, raising=False)
    module = _load(monkeypatch, tmp_path)
    assert module.persistent_storage_warning() is None
    sys.modules.pop("bot", None)


def test_mount_point_detection_reads_proc_mounts(tmp_path, monkeypatch):
    module = _load(monkeypatch, tmp_path, RAILWAY_PROJECT_ID="p")
    mounts = tmp_path / "mounts"
    mounts.write_text("overlay / overlay rw 0 0\n/dev/vdb /app/data ext4 rw 0 0\n", encoding="utf-8")
    assert module.is_mount_point("/app/data", mounts_file=mounts) is True
    assert module.is_mount_point("/app/data/sub", mounts_file=mounts) is False
    assert module.is_mount_point("/app", mounts_file=mounts) is False
    sys.modules.pop("bot", None)


def test_warning_names_the_fix_when_the_database_is_not_on_a_volume(tmp_path, monkeypatch):
    module = _load(monkeypatch, tmp_path, RAILWAY_PROJECT_ID="p")
    monkeypatch.setattr(module, "IS_CONTAINER_PLATFORM", True)
    mounts = tmp_path / "mounts"
    mounts.write_text("overlay / overlay rw 0 0\n", encoding="utf-8")
    warning = module.persistent_storage_warning(mounts_file=mounts)
    assert warning is not None
    assert "Volume" in warning and "/app/data" in warning
    sys.modules.pop("bot", None)


def test_no_warning_once_the_volume_is_mounted(tmp_path, monkeypatch):
    module = _load(monkeypatch, tmp_path, RAILWAY_PROJECT_ID="p")
    monkeypatch.setattr(module, "IS_CONTAINER_PLATFORM", True)
    monkeypatch.setattr(module, "DATABASE_FILE", __import__("pathlib").Path("/app/data/bot.db"))
    mounts = tmp_path / "mounts"
    mounts.write_text("overlay / overlay rw 0 0\n/dev/vdb /app/data ext4 rw 0 0\n", encoding="utf-8")
    assert module.persistent_storage_warning(mounts_file=mounts) is None
    sys.modules.pop("bot", None)


def test_the_banner_is_rendered_on_admin_pages(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    module = _load(monkeypatch, tmp_path, RAILWAY_PROJECT_ID="p")
    monkeypatch.setattr(module, "IS_CONTAINER_PLATFORM", True)
    client = TestClient(module.app, raise_server_exceptions=False)
    module.WEB_SESSIONS["s"] = {"expires": module.time.time() + 999}
    client.cookies.set(module.WEB_SESSION_COOKIE, "s")
    page = client.get("/admin?section=products").text
    assert "volume-warning" in page
    sys.modules.pop("bot", None)


def test_no_banner_on_a_server(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    for key in ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID", "RAILWAY_PUBLIC_DOMAIN"):
        monkeypatch.delenv(key, raising=False)
    module = _load(monkeypatch, tmp_path)
    client = TestClient(module.app, raise_server_exceptions=False)
    module.WEB_SESSIONS["s"] = {"expires": module.time.time() + 999}
    client.cookies.set(module.WEB_SESSION_COOKIE, "s")
    page = client.get("/admin?section=products").text
    assert "volume-warning" not in page
    sys.modules.pop("bot", None)
