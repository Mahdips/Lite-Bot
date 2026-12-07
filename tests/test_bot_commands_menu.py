"""The bot publishes its own command menu at start-up.

It never did, so on a token that previously belonged to another bot the
users kept seeing that bot's commands (/clearall, /restart, ...), which this
bot does not implement.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio

import bot


def test_public_command_menu_lists_only_commands_this_bot_implements():
    sent = []

    class FakeBot:
        async def set_my_commands(self, commands, scope=None, language_code=None):
            sent.append(([(c.command, c.description) for c in commands], scope))

        async def set_my_description(self, description):
            sent.append(("description", description))

    asyncio.run(bot.set_bot_commands(FakeBot()))
    public = next(c for c in sent if isinstance(c[0], list) and c[1] is None)
    commands = {name for name, _ in public[0]}
    assert commands == {"start", "help"}
    implemented = set()
    import pathlib
    import re

    source = pathlib.Path(bot.__file__).read_text(encoding="utf-8")
    implemented |= set(re.findall(r'Command\("([a-z]+)"\)', source))
    implemented.add("start")
    assert commands <= implemented, "the menu must not advertise a command that has no handler"


def test_startup_does_not_fail_when_the_menu_cannot_be_set():
    class BrokenBot:
        async def set_my_commands(self, commands, scope=None, language_code=None):
            raise RuntimeError("telegram unavailable")

        async def set_my_description(self, description):
            raise RuntimeError("telegram unavailable")

    asyncio.run(bot.set_bot_commands(BrokenBot()))  # must not raise
