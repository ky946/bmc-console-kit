# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""RFC 2217 serial-server data mode. The site owns baud rate and control lines."""

import asyncio

from bmc_console_kit.backends.serial import TCP, Stream
from bmc_console_kit.runtime.diagnostics import RuntimeFailure

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
BINARY, COM_PORT = 0, 44


class TelnetStream(Stream):
    def __init__(self, reader, writer):
        super().__init__(reader, writer)
        self.state = "data"
        self.command = None
        self.sub_length = 0
        self.accepted = set()
        self.initial = bytearray()

    async def decode(self, chunk):
        if self.state == "data":
            if IAC not in chunk:
                return chunk
            # An even-length run of IAC octets contains only escaped host bytes.
            if chunk.count(b"\xff\xff") * 2 == chunk.count(IAC):
                return chunk.replace(b"\xff\xff", b"\xff")

        data = bytearray()
        pending_reply = False
        pos = 0
        while pos < len(chunk):
            if self.state == "data":
                marker = chunk.find(b"\xff", pos)
                if marker < 0:
                    data.extend(chunk[pos:])
                    break
                data.extend(chunk[pos:marker])
                self.state = "command"
                pos = marker + 1
                continue
            value = chunk[pos]
            pos += 1
            if self.state == "command":
                if value in (DO, DONT, WILL, WONT):
                    self.command, self.state = value, "option"
                elif value == SB:
                    self.sub_length, self.state = 0, "sub"
                else:
                    if value == IAC:
                        data.append(value)
                    self.state = "data"
            elif self.state == "option":
                if value in (BINARY, COM_PORT):
                    if (self.command, value) in ((DONT, BINARY), (WONT, BINARY), (DONT, COM_PORT)):
                        raise RuntimeFailure("SerialNegotiationFailed")
                    self.accepted.add((self.command, value))
                elif self.command in (WILL, DO):
                    self.writer.write(bytes([IAC, DONT if self.command == WILL else WONT, value]))
                    pending_reply = True
                self.state = "data"
            elif self.state == "sub":
                self.sub_length += 1
                if self.sub_length > 512:
                    raise RuntimeFailure("SerialNegotiationFailed")
                if value == IAC:
                    self.state = "end"
            elif self.state == "end":
                self.state = "data" if value == SE else "sub"
        if pending_reply:
            await self.writer.drain()
        return bytes(data)

    async def negotiate(self):
        self.writer.write(bytes([IAC, WILL, BINARY, IAC, DO, BINARY, IAC, WILL, COM_PORT]))
        await self.writer.drain()
        required = {(DO, BINARY), (WILL, BINARY), (DO, COM_PORT)}
        async with asyncio.timeout(4):
            while not required.issubset(self.accepted):
                block = await self.reader.read(16384)
                if not block:
                    raise RuntimeFailure("SerialNegotiationFailed")
                self.initial.extend(await self.decode(block))
                if len(self.initial) > 16384:
                    raise RuntimeFailure("SerialNegotiationFailed")

    async def read(self):
        if self.initial:
            initial = bytes(self.initial)
            self.initial.clear()
            return initial
        while chunk := await self.reader.read(16384):
            if data := await self.decode(chunk):
                return data
        return b""

    async def send(self, data):
        await super().send(data.replace(b"\xff", b"\xff\xff"))


class RFC2217(TCP):
    async def open(self):
        stream = await super().open()
        telnet = TelnetStream(stream.reader, stream.writer)
        try:
            await telnet.negotiate()
        except TimeoutError:
            await telnet.close()
            raise RuntimeFailure("SerialNegotiationFailed") from None
        except BaseException:
            await telnet.close()
            raise
        return telnet
