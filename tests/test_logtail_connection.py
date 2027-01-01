"""Connection handling of the log tail, against a fake telnet server.

Regression (2026-12-30): after a short network drop the tail kept waiting on a
dead TCP connection. Three doorbell presses never reached Home Assistant.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import socket
import sys
import types
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "villa_gw"

if "aiohttp" not in sys.modules:
    stub = types.ModuleType("aiohttp")
    stub.ClientError = type("ClientError", (Exception,), {})
    stub.ClientSession = type("ClientSession", (), {})
    sys.modules["aiohttp"] = stub

pkg = types.ModuleType("villa_gw_tailtest")
pkg.__path__ = [str(PKG)]
sys.modules["villa_gw_tailtest"] = pkg
spec = importlib.util.spec_from_file_location("villa_gw_tailtest.gw_logtail", PKG / "gw_logtail.py")
tail = importlib.util.module_from_spec(spec)
sys.modules["villa_gw_tailtest.gw_logtail"] = tail
spec.loader.exec_module(tail)

NOW = "2026-12-30 10:22:00"


def ring(ts: str) -> str:
    return f"{ts}.004 INFO  [call_btn_trigger avlink-server.c:637]: call_btn_trigger key_index=1"


class FakeGw:
    """Answers the tail command; `log` is the file, `push()` appends live."""

    def __init__(self, log=()):
        self.log = list(log)
        self.now = NOW
        self.sessions: list[asyncio.StreamWriter] = []
        self.commands: list[str] = []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()
        for w in self.sessions:
            w.close()

    async def _serve(self, reader, writer):
        writer.write(b"/ # ")
        cmd = (await reader.readline()).decode()
        self.commands.append(cmd)
        out = [cmd.rstrip()]  # telnet echoes the command
        if "date" in cmd:
            out += [f"{tail.MARK_NOW} {self.now}", *self.log[-50:], tail.MARK_LIVE]
        else:
            out += self.log[-10:]  # plain `tail -F` prints the last ten lines
        writer.write(("\r\n".join(out) + "\r\n").encode())
        self.sessions.append(writer)
        with contextlib.suppress(Exception):
            await reader.read()

    def push(self, line: str):
        self.log.append(line)
        self.sessions[-1].write((line + "\r\n").encode())


async def until(cond, timeout=6.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.02)


def run(monkeypatch, log, scenario):
    async def main():
        async with FakeGw(log) as gw:
            monkeypatch.setattr(tail, "PORT_TELNET", gw.port)
            monkeypatch.setattr(tail, "BACKOFF_INITIAL_S", 0.05)
            client = tail.VillaGwLogTailMixin()
            client._host = "127.0.0.1"
            events: list[dict] = []

            async def handler(ev):
                events.append(ev)

            task = asyncio.create_task(client.stream_log_events(handler))
            try:
                await until(lambda: gw.sessions)
                await asyncio.sleep(0.2)
                await scenario(gw, client, events)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    asyncio.run(main())


def test_old_ring_in_log_does_not_ring_again_on_connect(monkeypatch):
    async def scenario(gw, client, events):
        assert events == []
        gw.push(ring("2026-12-30 10:22:05"))
        await until(lambda: events)
        assert events == [{"type": "doorbell_ringing", "key_index": 1}]

    run(monkeypatch, [ring("2026-12-30 10:21:52")], scenario)


def test_ring_missed_during_drop_is_delivered_once(monkeypatch):
    async def scenario(gw, client, events):
        gw.push(ring("2026-12-30 10:22:05"))
        await until(lambda: len(events) == 1)
        gw.log.append(ring("2026-12-30 10:22:20"))  # written while disconnected
        gw.now = "2026-12-30 10:22:30"
        gw.sessions[-1].close()
        await until(lambda: len(gw.sessions) == 2)
        await until(lambda: len(events) == 2)
        await asyncio.sleep(0.2)
        assert len(events) == 2  # first ring is not repeated

    run(monkeypatch, [], scenario)


def test_stale_missed_ring_is_not_delivered(monkeypatch):
    async def scenario(gw, client, events):
        gw.log.append(ring("2026-12-30 10:22:20"))
        gw.now = "2026-12-30 10:25:00"
        gw.sessions[-1].close()
        await until(lambda: len(gw.sessions) == 2)
        await asyncio.sleep(0.3)
        assert events == []

    run(monkeypatch, [], scenario)


def test_resync_replaces_silent_connection_and_recovers_ring(monkeypatch):
    async def scenario(gw, client, events):
        gw.log.append(ring("2026-12-30 10:22:20"))  # never arrives on session 1
        gw.now = "2026-12-30 10:22:22"
        client.request_log_resync()
        await until(lambda: events, timeout=3)
        assert len(gw.sessions) == 2 and len(events) == 1

    run(monkeypatch, [], scenario)


def test_clock_set_back_does_not_drop_live_lines(monkeypatch):
    async def scenario(gw, client, events):
        gw.push(ring("2026-12-30 10:22:05"))
        gw.push(ring("2026-12-30 09:22:10"))
        await until(lambda: len(events) == 2)

    run(monkeypatch, [], scenario)


def test_keepalive_is_enabled(monkeypatch):
    async def scenario(gw, client, events):
        sock = client._tail_writer.get_extra_info("socket")
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        if hasattr(socket, "TCP_KEEPINTVL"):
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == tail.KEEPALIVE_INTERVAL_S

    run(monkeypatch, [], scenario)


def test_backoff_starts_over_after_a_working_session(monkeypatch):
    client = tail.VillaGwLogTailMixin()
    client._host = "x"
    delays: list[float] = []

    async def session(_handler):
        client._tail_connected = True
        raise TimeoutError("keepalive")

    async def sleep(d):
        delays.append(d)
        if len(delays) == 6:
            raise asyncio.CancelledError

    monkeypatch.setattr(client, "_tail_once", session, raising=False)
    monkeypatch.setattr(tail.asyncio, "sleep", sleep)
    with contextlib.suppress(asyncio.CancelledError):
        asyncio.run(client.stream_log_events(None))
    assert max(delays) <= tail.BACKOFF_INITIAL_S * 1.5
