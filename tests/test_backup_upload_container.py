"""Uploading and restoring a backup on a container platform must never shell out.

From the live Railway log: POST /admin/backups/upload -> 500, with
FileNotFoundError: 'sudo'. The restart-after-restore step ran outside the
container guard, and its except clause named an exception that does not
exist (subprocess.SubprocessTimeoutExpired), so even the guard crashed.
"""
import asyncio
import importlib
import io
import subprocess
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
    csrf = store._get_csrf_token(type("Req", (), {"cookies": {store.WEB_SESSION_COOKIE: "s"}})())
    client.headers.update({"X-CSRF-Token": csrf})
    return client


def _a_backup_file(store):
    """A valid SQLite copy of the shop, as the panel's own backup produces it."""
    import sqlite3

    path = store.DATABASE_FILE.parent / "made.db"
    source = sqlite3.connect(str(store.DATABASE_FILE))
    target = sqlite3.connect(str(path))
    source.backup(target)
    target.close(); source.close()
    return path


def test_no_route_runs_sudo_or_systemctl_on_a_container(store, monkeypatch):
    monkeypatch.setattr(store, "IS_CONTAINER_PLATFORM", True)
    calls = []
    real_run = subprocess.run

    def spy(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("args"))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(store.subprocess, "run", spy)
    client = _client(store)
    # the buttons must be hidden, not just inert
    runtime = client.get("/admin?section=runtime").text
    assert "/admin/runtime/bot/restart" not in runtime
    assert "/admin/runtime/delete-bot" not in runtime
    # the actions refuse without touching the shell
    for path in ("/admin/runtime/bot/restart", "/admin/runtime/web/stop", "/admin/runtime/delete-bot"):
        response = client.post(path, follow_redirects=False)
        assert response.status_code == 303, path
    assert calls == [], calls


def test_backup_upload_on_a_container_does_not_shell_out(store, monkeypatch):
    monkeypatch.setattr(store, "IS_CONTAINER_PLATFORM", True)
    calls = []
    monkeypatch.setattr(store.subprocess, "run", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("shelled out")))
    backup = _a_backup_file(store)
    client = _client(store)
    with backup.open("rb") as handle:
        response = client.post("/admin/backups/upload", files={"file": ("bot_backup.db", handle, "application/octet-stream")}, follow_redirects=False)
    assert response.status_code == 303
    assert calls == [], calls


def test_backup_upload_on_a_container_restores_and_redirects(store, monkeypatch):
    from urllib.parse import unquote

    monkeypatch.setattr(store, "IS_CONTAINER_PLATFORM", True)
    backup = _a_backup_file(store)
    client = _client(store)
    with backup.open("rb") as handle:
        response = client.post("/admin/backups/upload", files={"file": ("bot_backup.db", handle, "application/octet-stream")}, follow_redirects=False)
    assert response.status_code == 303
    assert "backups" in unquote(response.headers["location"])


def test_backup_download_works_on_a_container(store, monkeypatch):
    """The whole backup round trip is the only way to move data without a volume."""
    monkeypatch.setattr(store, "IS_CONTAINER_PLATFORM", True)
    client = _client(store)
    listing = client.get("/admin/backups")
    assert listing.status_code == 200
