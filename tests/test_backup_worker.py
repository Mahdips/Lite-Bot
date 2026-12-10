import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ["ADMIN_IDS"] = "1"  # these tests use admin id 1; ignore the machine's own ADMIN_IDS
os.environ.setdefault("REQUIRED_CHANNEL", "")
os.environ.setdefault("BACKUP_INTERVAL_HOURS", "24")

import asyncio

import bot


def test_backup_interval_defaults_to_once_a_day():
    import os
    import subprocess
    import sys

    # the default is decided at import time: ask a fresh interpreter, so another
    # test's importlib/unload of `bot` cannot affect this one
    code = "import bot; print(bot.BACKUP_INTERVAL_HOURS)"
    env = {k: v for k, v in os.environ.items() if k != "BACKUP_INTERVAL_HOURS"}
    env.setdefault("BOT_TOKEN", "123456789:AAE-test-token-for-tests-only-0000000")
    env.setdefault("ADMIN_IDS", "1")
    env.setdefault("WEB_ONLY", "1")
    env["DATABASE_FILE"] = os.environ.get("DATABASE_FILE", "bot.db")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=os.path.dirname(os.path.abspath(bot.__file__)), timeout=120)
    assert out.returncode == 0, out.stderr[-600:]
    assert out.stdout.strip().splitlines()[-1] == "24"


def test_backup_caption_reads_once_a_day():
    assert bot.backup_caption("2026-01-01 03:00:00", 24) == (
        "💾 <b>بک‌آپ خودکار دیتابیس</b>\n\n"
        "🕐 زمان: 2026-01-01 03:00:00\n"
        "🔄 هر روز یک‌بار"
    )
    assert "هر ۶ ساعت" in bot.backup_caption("t", 6)
    assert "هر ۱۲ ساعت" in bot.backup_caption("t", 12)
    assert "هر ۲ روز یک‌بار" in bot.backup_caption("t", 48)


def test_prune_keeps_only_latest(tmp_path):
    # ساخت ۱۰ بک‌آپ ساختگی و بررسی اینکه فقط N تا نگه داشته می‌شوند
    created = []
    for i in range(10):
        path = tmp_path / f"bot_backup_2026010{i}_000000.db"
        path.write_bytes(b"x")
        import time

        t = time.time() + i
        os.utime(path, (t, t))
        created.append(path)

    removed = bot.prune_database_backups(tmp_path, keep=3)
    assert removed == 7
    remaining = sorted(tmp_path.glob("bot_backup_*.db"))
    assert len(remaining) == 3
    assert remaining[-1].name == created[-1].name


def test_backup_worker_sends_document_to_admins(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "worker.db")
    bot.init_database()

    captured = {}

    async def fake_send_document(chat_id, document, caption=None, **kwargs):
        captured["chat_id"] = chat_id
        captured["caption"] = caption

    monkeypatch.setattr(bot.bot, "send_document", fake_send_document)
    monkeypatch.setattr(bot, "BACKUP_INTERVAL_HOURS", 0)  # برای تست: بدون انتظار

    async def run_one_cycle():
        task = asyncio.create_task(bot.backup_worker())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_one_cycle())
    assert captured["chat_id"] == 1
    assert "بک‌آپ" in captured["caption"]
    assert "بک‌آپ خودکار" in captured["caption"]
