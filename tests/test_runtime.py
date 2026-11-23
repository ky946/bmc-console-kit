import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from consolekit.core.backend import UncertainOpen
from consolekit.runtime.main import Session
from consolekit.runtime.rfb import VERSION, HeldInput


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
    reader = asyncio.StreamReader()
    reader.feed_data(hello)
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
