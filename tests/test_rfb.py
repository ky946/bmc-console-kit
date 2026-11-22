import asyncio
import struct
from contextlib import suppress

import pytest

from consolekit.runtime.rfb import HeldInput, RFBError, client_message, send_input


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
