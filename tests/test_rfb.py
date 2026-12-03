# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import struct
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from bmc_console_kit.runtime import rfb
from bmc_console_kit.runtime.rfb import (
    HeldInput,
    RFBError,
    ServerStream,
    client_message,
    send_input,
)


class Capture:
    def __init__(self):
        self.messages = []

    async def send(self, data):
        self.messages.append(data)


def key(pressed, symbol):
    return struct.pack("!BBHI", 4, pressed, 0, ord(symbol))


@pytest.mark.parametrize("read_only", [False, True])
async def test_fragmented_input_and_disconnect(read_only):
    reader = asyncio.StreamReader()
    capture = Capture()
    held = HeldInput()
    first = key(1, "K")
    pointer = b"\x05\x01\x00\x05\x00\x06"
    update = b"\x03\x00\x00\x00\x00\x00\x00\x08\x00\x08"
    task = asyncio.create_task(send_input(reader, capture, held, read_only, 0))
    reader.feed_data(first[:3])
    await asyncio.sleep(0)
    assert capture.messages == []
    reader.feed_data(first[3:] + pointer + update)
    reader.feed_eof()
    with suppress(asyncio.IncompleteReadError):
        await task
    await held.release(capture)
    if read_only:
        assert capture.messages == [update]
    else:
        assert capture.messages == [first, pointer, update, key(0, "K"), b"\x05\x00" + pointer[2:]]


async def test_unrecognized_input_fails_closed():
    reader = asyncio.StreamReader()
    reader.feed_data(b"\x02\x00" + struct.pack("!H", 513))
    reader.feed_eof()
    with pytest.raises(RFBError, match="encoding list"):
        await client_message(reader)


async def test_handshake_preserves_first_server_payload_across_frame_boundaries():
    server_init = b"server-init"
    connection = Mock(
        read=AsyncMock(
            side_effect=[
                rfb.VERSION[:5],
                rfb.VERSION[5:] + b"\x01\x01",
                bytes(4) + server_init,
                b"",
            ]
        ),
        send=AsyncMock(),
    )
    source = ServerStream(connection)
    reader = asyncio.StreamReader()
    reader.feed_data(b"\x01\x00")
    writer = Mock(drain=AsyncMock())

    await rfb.negotiate(source, reader, writer)
    await source.pump(writer)

    assert connection.send.await_args_list == [call(rfb.VERSION), call(b"\x01"), call(b"\x01")]
    assert writer.write.call_args_list == [call(b"\x01\x01"), call(bytes(4)), call(server_init)]


@pytest.mark.parametrize(
    ("replies", "reason"),
    [
        ([b"RFB 003.003\n"], "version"),
        ([rfb.VERSION + b"\x01\x02"], "security type"),
        ([rfb.VERSION + b"\x01\x01" + b"\x00\x00\x00\x01"], "security result"),
    ],
)
async def test_handshake_rejects_unsupported_upstream(replies, reason):
    connection = Mock(read=AsyncMock(side_effect=replies), send=AsyncMock())
    writer = Mock(drain=AsyncMock())

    with pytest.raises(RFBError, match=reason):
        await rfb.negotiate(ServerStream(connection), asyncio.StreamReader(), writer)

    writer.write.assert_not_called()


async def test_key_interval_delays_keydowns_and_preserves_releases(monkeypatch):
    clock = 0.0
    observed = []
    reader = asyncio.StreamReader()
    messages = [key(1, "A"), key(0, "A"), key(1, "B"), key(0, "B")]
    reader.feed_data(b"".join(messages))
    reader.feed_eof()

    async def sleep(delay):
        nonlocal clock
        clock += delay

    async def send(message):
        observed.append((clock, message))

    loop = SimpleNamespace(time=lambda: clock)
    monkeypatch.setattr(rfb, "asyncio", SimpleNamespace(get_running_loop=lambda: loop, sleep=sleep))
    held = HeldInput()

    with pytest.raises(asyncio.IncompleteReadError):
        await send_input(reader, SimpleNamespace(send=send), held, False, 0.25)

    assert observed == list(zip([0, 0, 0.25, 0.25], messages, strict=True))
    assert held.keys == {}


async def test_disconnect_releases_outstanding_extended_key():
    key_down = struct.pack("!BBHII", 255, 0, 1, ord("A"), 30)
    key_up = struct.pack("!BBHII", 255, 0, 0, ord("A"), 30)
    reader = asyncio.StreamReader()
    reader.feed_data(key_down)
    reader.feed_eof()
    capture = Capture()
    held = HeldInput()

    with pytest.raises(asyncio.IncompleteReadError):
        await send_input(reader, capture, held, False, 0)
    await held.release(capture)

    assert capture.messages == [key_down, key_up]
