# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import struct
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp import web
from jsonschema import Draft202012Validator

from bmc_console_kit.core.backend import UncertainOpen
from bmc_console_kit.runtime import main as runtime_module
from bmc_console_kit.runtime.diagnostics import RuntimeFailure
from bmc_console_kit.runtime.main import MAX_PENDING_INPUT, Session, ViewerReader
from bmc_console_kit.runtime.rfb import VERSION, HeldInput


async def test_management_readiness_and_authenticated_stop(session, monkeypatch):
    # Exercise the shipped management routes on an ephemeral loopback port.
    site = web.TCPSite
    monkeypatch.setattr(web, "TCPSite", lambda runner, host, port: site(runner, "127.0.0.1", 0))
    session.stop_token = "test-token"
    shutdown = asyncio.Event()
    runner = await session.start_management(shutdown)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{runner.addresses[0][1]}", trust_env=False
        ) as client:
            ready = await client.get("/readyz")
            assert ready.status_code == 200 and ready.json()["stage"] == "ListenerReady"
            session.safe_to_attach = False
            session.report("UpstreamCloseUnconfirmed")
            unavailable = await client.get("/readyz")
            assert (
                unavailable.status_code == 503
                and unavailable.json()["reason"] == session.diagnostic
            )
            assert (await client.post("/stop")).status_code == 403 and not shutdown.is_set()
            accepted = await client.post("/stop", headers={"Authorization": "Bearer test-token"})
            assert accepted.status_code == 202 and shutdown.is_set()
    finally:
        await runner.cleanup()


async def test_runtime_deadline_includes_listener_startup(session, monkeypatch):
    clock = [datetime.now(UTC)]
    session.deadline = clock[0] + timedelta(seconds=30)
    monkeypatch.setattr(runtime_module, "datetime", Mock(now=lambda tz: clock[0]))
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", Mock())
    listen = session.listen
    servers = []

    async def bind(host, port):
        server = await listen("127.0.0.1", 0)
        servers.append(server)
        clock[0] += timedelta(seconds=31)
        return server

    monkeypatch.setattr(session, "listen", bind)
    async with asyncio.timeout(1):
        assert await session.serve(0)
    assert len(servers) == 1 and not servers[0].is_serving()


def test_runtime_and_published_schema_agree_on_transport_and_history():
    schema = Path(__file__).resolve().parents[1] / "contracts/runtime-config.schema.json"
    validator = Draft202012Validator(json.loads(schema.read_text()))
    validator.check_schema(validator.schema)
    transports = (None, "rfb-3.8-none", "serial-raw", "serial-gateway-v1", "typo")
    for kind, transport, history in product(
        (None, "Graphical", "Serial"), transports, (None, False, -1, 0, 1, 3600, 3601)
    ):
        settings = {
            "backend": "serial-tcp" if kind == "Serial" else "rfb-fixture",
            "endpoint": {"address": "127.0.0.1", "port": 5900, "path": "/", "server_name": None},
            "accessMode": "ReadOnly",
            "expiresAt": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
            "stopToken": "0" * 64,
        }
        for key, value in (
            ("consoleType", kind),
            ("transport", transport),
            ("historySeconds", history),
        ):
            if value is not None:
                settings[key] = value
        if validator.is_valid(settings):
            Session(settings, {})
        else:
            with pytest.raises(RuntimeFailure, match="RuntimeConfigurationInvalid"):
                Session(settings, {})


@pytest.fixture
def session():
    return Session(
        {
            "backend": "rfb-fixture",
            "endpoint": {"address": "127.0.0.1", "port": 5900, "path": "/rfb", "server_name": None},
            "accessMode": "ReadWrite",
            "expiresAt": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
        },
        {},
    )


async def test_stop_waits_for_upstream_cleanup_already_in_progress(session):
    started = asyncio.Event()
    release = asyncio.Event()

    async def draining():
        task = asyncio.current_task()
        session.active.add(task)
        session.draining.add(task)
        started.set()
        await release.wait()

    current = asyncio.create_task(draining())
    await started.wait()
    shutdown = asyncio.create_task(session.stop_connections())
    await asyncio.sleep(0)
    assert not current.cancelled()
    assert not shutdown.done()
    release.set()
    await shutdown
    assert current.done()
    assert not current.cancelled()


def viewer(hello):
    reader = ViewerReader()
    reader.feed_data(hello)
    if not hello:
        reader.feed_eof()
    return reader, Mock(drain=AsyncMock())


async def test_tcp_probe_does_not_open_bmc_session(session):
    session.backend = Mock(open=AsyncMock())
    reader, writer = viewer(b"")

    await session.handle(reader, writer)

    writer.write.assert_called_once_with(VERSION)
    writer.close.assert_called()
    session.backend.open.assert_not_awaited()
    assert session.idle.is_set()
    assert session.safe_to_attach


async def test_uncertain_open_blocks_next_viewer(session):
    session.backend = Mock(open=AsyncMock(side_effect=UncertainOpen))
    reader, writer = viewer(VERSION)
    await session.handle(reader, writer)

    next_reader, next_writer = viewer(VERSION)
    await session.handle(next_reader, next_writer)

    session.backend.open.assert_awaited_once()
    next_writer.close.assert_called_once()
    next_writer.write.assert_not_called()
    assert session.idle.is_set()
    assert not session.safe_to_attach


async def test_timed_out_backend_response_is_redacted_and_prevents_reattach(session, caplog):
    async def open_backend():
        raise UncertainOpen from httpx.ReadTimeout("private BMC endpoint")

    session.backend = Mock(open=open_backend)
    reader, writer = viewer(VERSION)

    await session.handle(reader, writer)

    assert session.diagnostic == "BMCResponseTimeout"
    assert not session.safe_to_attach
    assert "private BMC endpoint" not in caplog.text


async def test_expired_session_rejects_viewer_before_handshake(session):
    session.deadline = datetime(2000, 1, 1, tzinfo=UTC)
    session.backend = Mock(open=AsyncMock())
    reader, writer = viewer(VERSION)

    await session.handle(reader, writer)

    writer.close.assert_called_once()
    writer.write.assert_not_called()
    session.backend.open.assert_not_awaited()


@pytest.mark.parametrize(
    ("close_ok", "release_error", "can_reattach"),
    [(True, None, True), (False, None, False), (True, OSError(), False)],
)
async def test_reattach_requires_confirmed_input_reset_and_backend_close(
    session, close_ok, release_error, can_reattach
):
    connection = Mock(
        send=AsyncMock(side_effect=release_error),
        close=AsyncMock(return_value=close_ok),
    )
    held = HeldInput(pointer=b"\x05\x00\x00\x05\x00\x06")

    await session.close_connection(connection, held)

    connection.send.assert_awaited_once_with(held.pointer)
    connection.close.assert_awaited_once()
    assert session.safe_to_attach is can_reattach


@pytest.mark.parametrize("interval", [250, 750])
async def test_peer_eof_discards_buffered_input_and_reconnects(interval):
    from tests.firmware.run import type_input, viewer
    from tests.load import runtime

    async with asyncio.timeout(4):
        async with runtime("rfb-fixture", interval=interval) as (port, fixture, session):
            upstream = session.backend
            messages = []
            pointer_down = b"\x05\x01\x00\x05\x00\x06"
            pointer_up = b"\x05\x00" + pointer_down[2:]
            pointer_pressed = asyncio.Event()

            async def tracked_open():
                connection = await upstream.open()
                send = connection.send

                async def track(message):
                    await send(message)
                    messages.append(message)
                    if message == pointer_down:
                        pointer_pressed.set()

                connection.send = track
                return connection

            session.backend = Mock(open=tracked_open)
            async with viewer(port) as (write, _, _):
                await write(struct.pack("!BBHI", 4, 1, 0, ord("K")) + pointer_down)
                await type_input(write, "IT")
                async with fixture.changed:
                    await fixture.changed.wait_for(lambda: fixture.text == "K")
                await pointer_pressed.wait()
            await session.idle.wait()
            assert fixture.text == "K"
            assert struct.pack("!BBHI", 4, 0, 0, ord("K")) in messages
            assert pointer_up in messages
            async with viewer(port) as (write, _, _):
                await type_input(write, "4")
                async with fixture.changed:
                    await fixture.changed.wait_for(lambda: fixture.text == "K4")
            await session.idle.wait()
            assert session.safe_to_attach


async def test_failed_release_remains_held_for_cleanup():
    from bmc_console_kit.runtime.rfb import send_input

    key_down = struct.pack("!BBHI", 4, 1, 0, ord("K"))
    key_up = struct.pack("!BBHI", 4, 0, 0, ord("K"))
    pointer_down = b"\x05\x01\x00\x05\x00\x06"
    pointer_up = b"\x05\x00" + pointer_down[2:]
    for down, up in ((key_down, key_up), (pointer_down, pointer_up)):
        reader = asyncio.StreamReader()
        reader.feed_data(down + up)
        held = HeldInput()
        connection = Mock(send=AsyncMock(side_effect=[None, OSError(), None]))
        with pytest.raises(OSError):
            await send_input(reader, connection, held, False, 0)
        await held.release(connection)
        assert [args.args[0] for args in connection.send.await_args_list] == [down, up, up]


async def test_excess_viewer_input_signals_disconnect_before_transport_reads_pause():
    reader = ViewerReader()
    reader.feed_data(b"x" * MAX_PENDING_INPUT)
    assert not reader.disconnected.is_set()
    assert await reader.readexactly(1) == b"x"
    reader.feed_data(b"x")
    assert not reader.disconnected.is_set()

    reader.feed_data(b"xx")

    assert reader.disconnected.is_set()
    with pytest.raises(RuntimeFailure, match="ViewerInputQueueFull"):
        await reader.readexactly(1)
