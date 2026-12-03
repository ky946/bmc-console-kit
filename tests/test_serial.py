# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import os
import pty
import termios
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest

from bmc_console_kit.backends.serial import SSH, NICoSSH, nico_login
from bmc_console_kit.core.backend import Endpoint
from bmc_console_kit.runtime.main import Session
from bmc_console_kit.runtime.probe import probe
from bmc_console_kit.runtime.serial import HISTORY, LIMIT, OK, PURGE, READ, WRITE, History
from bmc_console_kit.terminal import raw_terminal


@asynccontextmanager
async def target(*, mode="ReadWrite", native=False, retention=0, backend="serial-tcp"):
    connections = asyncio.Queue()
    server = await asyncio.start_server(lambda r, w: connections.put_nowait((r, w)), "127.0.0.1", 0)
    config = {
        "consoleType": "Serial",
        "transport": "serial-raw" if native else "serial-gateway-v1",
        "accessMode": mode,
        "historySeconds": retention,
        "backend": backend,
        "endpoint": {
            "address": "127.0.0.1",
            "port": server.sockets[0].getsockname()[1],
            "path": "/",
            "server_name": None,
        },
        "expiresAt": (datetime.now(UTC) + timedelta(seconds=45)).isoformat(),
    }
    s = Session(config, {})
    runtime = await s.listen("127.0.0.1", 0)
    try:
        async with server, runtime, asyncio.timeout(15):
            yield s, runtime.sockets[0].getsockname()[1], connections
    finally:
        await s.stop_connections()
        while not connections.empty():
            _, w = connections.get_nowait()
            w.close()


async def connect(port, verb, *, accepted=True):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(verb)
    await writer.drain()
    if accepted:
        assert await reader.readexactly(len(OK)) == OK
    return reader, writer


async def test_shared_observation_readonly_handoff_no_control_bytes_or_replay():
    async with target(retention=10) as (s, port, connections):
        observer, ow = await connect(port, READ)
        reader, writer = await connect(port, WRITE)
        host, out = await connections.get()
        try:
            assert connections.empty()
            ow.write(b"\x1b[1;1R\xff\xf3")
            await ow.drain()
            writer.write(b"\r\x03\x00\xff")
            await writer.drain()
            assert await host.readexactly(4) == b"\r\x03\x00\xff"
            out.write(b"boot\r\n")
            await out.drain()
            assert await reader.readexactly(6) == await observer.readexactly(6) == b"boot\r\n"
            busy, bw = await connect(port, WRITE, accepted=False)
            assert await busy.read() == b""
            bw.close()
            writer.close()
            while s.serial.writer:
                await asyncio.sleep(0.01)
            _, next_writer = await connect(port, WRITE)
            next_writer.write(b"go")
            await next_writer.drain()
            assert await host.readexactly(2) == b"go"
            next_writer.close()
            hist, hw = await connect(port, HISTORY)
            assert await hist.read() == b"boot\r\n"
            hw.close()
            cleared, cw = await connect(port, PURGE)
            assert await cleared.read() == b""
            cw.close()
        finally:
            ow.close()
            writer.close()
            out.close()
        await s.idle.wait()
        assert s.safe_to_attach


async def test_native_readonly_is_silent_and_keeps_single_writer_claim():
    async with target(native=True, mode="ReadOnly") as (s, port, connections):
        r, w = await asyncio.open_connection("127.0.0.1", port)
        host, out = await connections.get()
        w.write(b"\x1b[0n\r\x03")
        await w.drain()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(host.read(1), 0.1)
        out.write(b"BIOS")
        await out.drain()
        assert await r.readexactly(4) == b"BIOS"
        w.close()
        await s.idle.wait()
        out.close()


async def test_unknown_cleanup_prevents_next_attach():
    async with target() as (s, port, _):
        upstream = Mock(
            read=AsyncMock(side_effect=lambda: None), close=AsyncMock(return_value=False)
        )

        async def quiet():
            await asyncio.Future()

        upstream.read = quiet
        s.backend.open = AsyncMock(return_value=upstream)
        _, w = await connect(port, WRITE)
        w.close()
        await s.idle.wait()
        assert not s.safe_to_attach and s.diagnostic == "UpstreamCloseUnconfirmed"
        r, w = await connect(port, WRITE, accepted=False)
        assert await r.read() == b""
        w.close()


async def test_probe_reports_quiet_uart_without_input():
    async with target() as (s, _, connections):
        result = await probe(s)
        assert result == {"ok": True, "reason": "QuietUART", "cleanupConfirmed": True}
        host, w = await connections.get()
        assert await host.read() == b""
        w.close()


@pytest.mark.parametrize("banner", [b"", b"boot"])
async def test_native_probe_observes_uart_after_slow_open(banner):
    async with target(native=True) as (session, port, connections):
        open_transport = session.backend.open

        async def delayed_open():
            await asyncio.sleep(3.2)  # Longer than the quiet UART observation.
            return await open_transport()

        session.backend.open = delayed_open
        probing = asyncio.create_task(probe(session))
        host, uart = await connections.get()
        uart.write(banner)
        await uart.drain()
        try:
            assert await probing == {
                "reason": "FirstHostByte" if banner else "QuietUART",
                "cleanupConfirmed": True,
                "ok": True,
            }
            assert await host.read() == b""  # Neither a preamble nor a keystroke reached the UART.
        finally:
            uart.close()
            await uart.wait_closed()
        session.backend.open = open_transport
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        host, uart = await connections.get()
        try:
            uart.write(b"new banner")
            assert await reader.readexactly(10) == b"new banner"
            writer.write(b"key")
            assert await host.readexactly(3) == b"key"
        finally:
            writer.close()
            uart.close()
            await session.idle.wait()


async def test_native_probe_can_retry_after_definite_open_failure():
    async with target(native=True) as (session, _, connections):
        open_transport = session.backend.open
        session.backend.open = AsyncMock(side_effect=ConnectionRefusedError())
        assert await probe(session) == {
            "ok": False,
            "reason": "BMCUnreachable",
            "cleanupConfirmed": True,
        }
        session.backend.open = open_transport
        probing = asyncio.create_task(probe(session))
        host, uart = await connections.get()
        try:
            uart.write(b"ready")
            assert await probing == {
                "ok": True,
                "reason": "FirstHostByte",
                "cleanupConfirmed": True,
            }
            assert await host.read() == b""
        finally:
            uart.close()
            await uart.wait_closed()


async def test_history_byte_and_time_bound(monkeypatch):
    clock = [100]
    monkeypatch.setattr("bmc_console_kit.runtime.serial.time.monotonic", lambda: clock[0])
    history = History(3)
    for _ in range(40):
        history.append(b"x" * 16384)
    assert len(history.snapshot()) == LIMIT
    clock[0] += 4
    assert history.snapshot() == b""


def test_terminal_restored_on_exception():
    master, slave = pty.openpty()
    try:
        original = termios.tcgetattr(slave)
        with pytest.raises(KeyboardInterrupt), raw_terminal(slave):
            assert not termios.tcgetattr(slave)[3] & termios.ICANON
            raise KeyboardInterrupt
        assert termios.tcgetattr(slave) == original
    finally:
        os.close(slave)
        os.close(master)


INSTANCE = "00000000-0000-4000-8000-000000000001"


def test_nico_rest_mapping_and_allocation_fencing():
    ep = {
        "address": "192.0.2.10",
        "port": 2222,
        "server_name": "console.example",
        "path": "/" + INSTANCE,
    }
    row = {
        "id": INSTANCE,
        "tenantId": "tenant",
        "serialConsoleUrl": f"ssh://{INSTANCE}@console.example",
    }
    assert nico_login(row, INSTANCE, "tenant", ep) == INSTANCE
    for changed in (
        {"tenantId": "another"},
        {"id": "other"},
        {"serialConsoleUrl": "ssh://admin@console.example"},
        {"serialConsoleUrl": row["serialConsoleUrl"] + "/path"},
    ):
        with pytest.raises(ValueError):
            nico_login({**row, **changed}, INSTANCE, "tenant", ep)


@asynccontextmanager
async def tenant_ssh():
    detached = asyncio.Event()
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    host_key = asyncssh.generate_private_key("ssh-ed25519")

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return username == INSTANCE and key == client_key.convert_to_public()

    async def shell(p):
        try:
            while data := await p.stdin.read(16384):
                p.stdout.write(data)
        finally:
            detached.set()

    async with await asyncssh.create_server(
        Server, "127.0.0.1", 0, server_host_keys=[host_key], encoding=None, process_factory=shell
    ) as server:
        port = server.get_port()
        ep = Endpoint("127.0.0.1", port, "/" + INSTANCE, None)
        creds = {
            "username": INSTANCE,
            "ssh-key": client_key.export_private_key().decode(),
            "known_hosts": f"[127.0.0.1]:{port} " + host_key.export_public_key().decode(),
        }
        yield ep, creds, detached


async def test_tenant_ssh_peer_key_and_allocation():
    async with tenant_ssh() as (ep, creds, detached):
        stream = await NICoSSH(ep, creds).open()
        await stream.send(b"\r\xff")
        assert await asyncio.wait_for(stream.read(), 2) == b"\r\xff" and await stream.close()
        await asyncio.wait_for(detached.wait(), 2)
        with pytest.raises(Exception, match="SSHPeerUntrusted"):
            await SSH(
                ep,
                {
                    **creds,
                    "known_hosts": "127.0.0.1 "
                    + asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode(),
                },
            ).open()
        with pytest.raises(Exception, match="SSHAuthenticationFailed"):
            await SSH(ep, {**creds, "username": "another-allocation"}).open()


async def test_rfc2217_data_only_never_activates_break_or_modem_controls():
    from bmc_console_kit.backends.rfc2217 import BINARY, COM_PORT, DO, IAC, RFC2217, SB, SE, WILL

    opened = asyncio.Queue()
    async with await asyncio.start_server(
        lambda r, w: opened.put_nowait((r, w)), "127.0.0.1", 0
    ) as server:
        ep = Endpoint("127.0.0.1", server.sockets[0].getsockname()[1], "/", None)
        opening = asyncio.create_task(RFC2217(ep, {}).open())
        host, out = await opened.get()
        assert await host.readexactly(9) == bytes(
            [IAC, WILL, BINARY, IAC, DO, BINARY, IAC, WILL, COM_PORT]
        )
        out.write(
            bytes(
                [
                    IAC,
                    DO,
                    BINARY,
                    IAC,
                    WILL,
                    BINARY,
                    IAC,
                    DO,
                    COM_PORT,
                    IAC,
                    SB,
                    COM_PORT,
                    107,
                    1,
                    IAC,
                    SE,
                ]
            )
            + b"\xff\xff\rBOOT"
        )
        await out.drain()
        connection = await opening
        assert await connection.read() == b"\xff\rBOOT"
        await connection.send(b"\r\xff\xf3")
        assert await host.readexactly(4) == b"\r\xff\xff\xf3"
        assert await connection.close()
        out.close()


async def test_disconnect_during_paste_never_replays_tail_to_next_writer():
    async with target() as (session, port, _):
        started = asyncio.Event()
        received = bytearray()
        opens = 0

        class Recorder:
            async def read(self):
                await asyncio.Future()

            async def send(self, data):
                received.extend(data[:1])
                started.set()
                if data.startswith(b"P"):
                    await asyncio.Future()
                received.extend(data[1:])

            async def close(self):
                return True

        async def open_transport():
            nonlocal opens
            opens += 1
            return Recorder()

        session.backend.open = open_transport
        _, writer = await connect(port, WRITE)
        writer.write(b"PASTE" * 3500)
        await writer.drain()
        await started.wait()
        writer.close()
        await session.idle.wait()
        assert received == b"P"
        _, writer = await connect(port, WRITE)
        writer.write(b"NEW")
        await writer.drain()
        while len(received) < 4:
            await asyncio.sleep(0.01)
        writer.close()
        await session.idle.wait()
        assert received == b"PNEW" and opens == 2


async def test_boot_burst_and_slow_observer_keep_active_viewer_responsive():
    async with target() as (session, port, connections):
        healthy, hw = await connect(port, READ)
        _slow, sw = await connect(port, READ)
        from socket import SO_RCVBUF, SOL_SOCKET

        sw.get_extra_info("socket").setsockopt(SOL_SOCKET, SO_RCVBUF, 4096)
        _, uart = await connections.get()
        try:
            block = bytes(range(256)) * 64
            total = 8 << 20

            async def consume():
                for _ in range(total // len(block)):
                    assert await healthy.readexactly(len(block)) == block

            task = asyncio.create_task(consume())
            for _ in range(total // len(block)):
                uart.write(block)
                await uart.drain()
                await asyncio.sleep(0.001)
            await task
            assert session.safe_to_attach
            assert all(q.qsize() <= 8 for q in session.serial.peers.values())
        finally:
            uart.close()
            hw.close()
            sw.close()


async def test_rfc2217_refused_binary_closes_before_any_host_input():
    from bmc_console_kit.backends.rfc2217 import BINARY, DONT, IAC, RFC2217
    from bmc_console_kit.runtime.diagnostics import RuntimeFailure

    opened = asyncio.Queue()
    async with await asyncio.start_server(
        lambda r, w: opened.put_nowait((r, w)), "127.0.0.1", 0
    ) as server:
        endpoint = Endpoint("127.0.0.1", server.sockets[0].getsockname()[1], "/", None)
        opening = asyncio.create_task(RFC2217(endpoint, {}).open())
        reader, writer = await opened.get()
        await reader.readexactly(9)
        writer.write(bytes([IAC, DONT, BINARY]))
        await writer.drain()
        with pytest.raises(RuntimeFailure, match="SerialNegotiationFailed"):
            await opening
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.close()
        await writer.wait_closed()


async def test_rfc2217_wire_fragmentation_preserves_data_and_negotiation():
    from bmc_console_kit.backends.rfc2217 import (
        COM_PORT,
        DO,
        DONT,
        IAC,
        SB,
        SE,
        WILL,
        WONT,
        TelnetStream,
    )

    controls = bytes((IAC, SB, COM_PORT, 107, IAC, IAC, 1, IAC, SE, IAC, WILL, 50, IAC, DO, 51))
    expected = b"boot\xff\xff\x00\xff\x13done"
    wire = b"boot\xff\xff\xff\xff" + controls + b"\x00\xff\xff\x13done"
    reply = bytes((IAC, DONT, 50, IAC, WONT, 51))
    # Every two-read split, plus a peer that delivers one octet at a time.
    splits = [(wire[:i], wire[i:]) for i in range(len(wire) + 1)]
    splits.append(tuple(wire[i : i + 1] for i in range(len(wire))))
    for blocks in splits:
        control_bytes = bytearray()
        writer = Mock(write=control_bytes.extend, drain=AsyncMock())
        stream = TelnetStream(None, writer)
        assert b"".join([await stream.decode(block) for block in blocks]) == expected
        assert control_bytes == reply
        assert writer.drain.await_count >= 1


async def test_rfc2217_reads_host_output_while_keyboard_write_is_backpressured():
    from bmc_console_kit.backends.rfc2217 import TelnetStream

    draining = asyncio.Event()
    writable = asyncio.Event()

    async def drain():
        draining.set()
        await writable.wait()

    reader = asyncio.StreamReader()
    writer = Mock(drain=drain)
    stream = TelnetStream(reader, writer)
    key = asyncio.create_task(stream.send(b"k"))
    try:
        async with asyncio.timeout(2):
            await draining.wait()
            reader.feed_data(b"boot\x00\xff\xff\r\n")
            assert await stream.read() == b"boot\x00\xff\r\n"
            reader.feed_eof()
            assert await stream.read() == b""
            assert not key.done()
    finally:
        writable.set()
        await key
    writer.write.assert_called_once_with(b"k")


async def test_runtime_rechecks_expiry_after_transport_open():
    async with target() as (session, port, connections):
        original_open = session.backend.open
        opening = asyncio.Event()
        release = asyncio.Event()

        async def delayed_open():
            opening.set()
            await release.wait()
            return await original_open()

        session.backend.open = delayed_open
        async with asyncio.timeout(4):
            reader, writer = await connect(port, WRITE, accepted=False)
            try:
                await opening.wait()
                session.deadline = datetime.now(UTC) - timedelta(seconds=1)
                writer.write(b"expired-input")
                await writer.drain()
                release.set()
                assert await reader.read() == b""
                host, out = await connections.get()
                try:
                    assert await host.read() == b""
                finally:
                    out.close()
                    await out.wait_closed()
                await session.idle.wait()
                assert session.safe_to_attach
            finally:
                release.set()
                writer.close()
                await writer.wait_closed()


async def test_host_eof_preserves_all_queued_bytes_in_order(monkeypatch):
    from bmc_console_kit.runtime.serial import CHUNK

    async with target() as (session, port, _):
        output = asyncio.Queue()
        transport = Mock(read=output.get, close=AsyncMock(return_value=True))
        session.backend.open = AsyncMock(return_value=transport)
        reader, writer = await connect(port, READ)
        resume = asyncio.Event()
        try:
            downstream = next(iter(session.serial.peers))
            drain = downstream.drain
            draining = asyncio.Event()

            async def paused_drain():
                draining.set()
                await resume.wait()
                await drain()

            # Force the queued path and hold its first drain through upstream EOF.
            monkeypatch.setattr(downstream.transport, "get_write_buffer_size", lambda: 1)
            monkeypatch.setattr(downstream, "drain", paused_drain)
            expected = b"".join(bytes([index]) * CHUNK for index in range(LIMIT // CHUNK))
            output.put_nowait(expected)
            output.put_nowait(b"")
            async with asyncio.timeout(2):
                await draining.wait()
                await session.serial.output_task
                resume.set()
                assert await reader.read() == expected
                await session.idle.wait()
        finally:
            resume.set()
            writer.close()
            await writer.wait_closed()
        transport.close.assert_awaited_once()
        assert session.safe_to_attach


async def test_serial_history_read_does_not_wait_for_upstream_transition():
    async with target(retention=10) as (session, port, _):
        session.serial.history.append(b"recent output\r\n")
        async with session.serial.lock, asyncio.timeout(1):
            reader, writer = await connect(port, HISTORY)
            try:
                assert await reader.read() == b"recent output\r\n"
            finally:
                writer.close()
                await writer.wait_closed()
            await session.idle.wait()
