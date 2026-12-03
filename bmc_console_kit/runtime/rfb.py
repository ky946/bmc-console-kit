# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""RFB handshake and client message limits at the BMC boundary."""

import asyncio
import struct
from dataclasses import dataclass, field

from bmc_console_kit.core.backend import Connection

VERSION = b"RFB 003.008\n"
NONE = b"\x01"
MAX_ENCODINGS = 512
MAX_CLIPBOARD = 65536


class RFBError(Exception):
    pass


class ServerStream:
    def __init__(self, connection: Connection):
        self.connection = connection
        self.pending = bytearray()

    async def read_exactly(self, size: int) -> bytes:
        while len(self.pending) < size:
            data = await self.connection.read()
            if not data:
                raise EOFError
            self.pending.extend(data)
        result = bytes(self.pending[:size])
        del self.pending[:size]
        return result

    async def pump(self, writer: asyncio.StreamWriter) -> None:
        while True:
            if self.pending:
                data = bytes(self.pending)
                self.pending.clear()
            else:
                data = await self.connection.read()
            if not data:
                return
            writer.write(data)
            await writer.drain()


async def negotiate(
    source: ServerStream,
    client: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Terminate the None-security handshake on both sides."""
    if await source.read_exactly(12) != VERSION:
        raise RFBError("upstream RFB version")
    await source.connection.send(VERSION)
    count = (await source.read_exactly(1))[0]
    if count == 0 or NONE[0] not in await source.read_exactly(count):
        raise RFBError("upstream security type")
    await source.connection.send(NONE)
    if await source.read_exactly(4) != bytes(4):
        raise RFBError("upstream security result")

    writer.write(b"\x01" + NONE)
    await writer.drain()
    if await client.readexactly(1) != NONE:
        raise RFBError("client security type")
    writer.write(bytes(4))
    await writer.drain()
    await client.readexactly(1)
    await source.connection.send(b"\x01")


@dataclass
class HeldInput:
    keys: dict[bytes, bytes] = field(default_factory=dict)
    pointer: bytes | None = None

    def record(self, message: bytes) -> None:
        kind = message[0]
        if kind in (4, 255):
            extended = kind == 255
            key = message[4:] if extended else message[4:8]
            identity = bytes((kind,)) + key
            down = message[3] if extended else message[1]
            if down:
                up = bytearray(message)
                up[3 if extended else 1] = 0
                self.keys[identity] = bytes(up)
            else:
                self.keys.pop(identity, None)
        elif kind == 5:
            self.pointer = b"\x05\x00" + message[2:] if message[1] else None

    async def release(self, connection: Connection) -> None:
        for keys_up in self.keys.values():
            await connection.send(keys_up)
        if self.pointer is not None:
            await connection.send(self.pointer)


async def client_message(reader: asyncio.StreamReader) -> bytes:
    header = await reader.readexactly(1)
    kind = header[0]
    lengths = {0: 19, 2: 3, 3: 9, 4: 7, 5: 5, 6: 7, 150: 9, 255: 11}
    if kind not in lengths:
        raise RFBError("unsupported RFB client message")
    body = await reader.readexactly(lengths[kind])
    if kind == 2:
        count = struct.unpack("!H", body[1:])[0]
        if count > MAX_ENCODINGS:
            raise RFBError("encoding list exceeds limit")
        body += await reader.readexactly(count * 4)
    if kind == 6:
        length = struct.unpack("!I", body[3:])[0]
        if length > MAX_CLIPBOARD:
            raise RFBError("clipboard exceeds limit")
        body += await reader.readexactly(length)
    if kind == 255 and body[0] != 0:
        raise RFBError("unsupported extended key operation")
    return header + body


async def send_input(
    client: asyncio.StreamReader,
    connection: Connection,
    held: HeldInput,
    read_only: bool,
    key_interval: float,
    disconnected: asyncio.Event | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    last_key = None
    while True:
        message = await client_message(client)
        if message[0] in (4, 5, 6, 255) and read_only:
            continue
        press = message[0] == 5 and bool(message[1])
        if message[0] in (4, 255):
            down = message[1] if message[0] == 4 else message[3]
            press = bool(down)
            if down and key_interval:
                delay = key_interval - (loop.time() - last_key) if last_key is not None else 0
                if delay > 0:
                    await asyncio.sleep(delay)
                last_key = loop.time()
            if len(held.keys) >= 128 and down:
                raise RFBError("held keys exceed limit")
        if disconnected is not None and disconnected.is_set():
            return
        # Record a press before sending so an interrupted write can be reset.
        if press:
            held.record(message)
        await connection.send(message)
        if not press:
            held.record(message)
