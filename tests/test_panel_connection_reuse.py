"""Panel HTTP client must reuse connections instead of reconnecting per call."""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio
import json

import bot


async def _mock_panel(connections):
    async def handle(reader, writer):
        connections["accepted"] += 1
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                if length:
                    await reader.readexactly(length)
                body = json.dumps({"success": True, "obj": [{"id": 1, "remark": "in", "protocol": "vless", "port": 443}]}).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, OSError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def test_panel_requests_reuse_one_connection():
    connections = {"accepted": 0}

    async def run():
        server, port = await _mock_panel(connections)
        try:
            client = bot.XUIClient({"base_url": f"http://127.0.0.1:{port}", "api_token": "t" * 12})
            for _ in range(5):
                assert await client.list_inbounds() == [{"id": 1, "remark": "in", "protocol": "vless", "port": 443}]
        finally:
            # Release the keep-alive connection, then stop the server.
            await bot.close_panel_clients()
            server.close()

    asyncio.run(run())
    assert connections["accepted"] == 1, connections


def test_shared_client_is_not_reused_across_event_loops():
    """A client bound to a closed loop must never be handed to a new loop."""
    seen = []

    async def grab():
        seen.append(bot._shared_http_client())

    asyncio.run(grab())
    asyncio.run(grab())
    assert seen[0] is not seen[1]
