# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Disposable RFB host surrogate for the ConsoleKit browser and firmware tests."""

import asyncio
import struct

VERSION = b"RFB 003.008\n"
WIDTH, HEIGHT = 128, 40
PIXEL_FORMAT = struct.pack("!BBBBHHHBBBxxx", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
GLYPHS = {
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "I": ("11111", "00100", "00100", "00100", "00100", "00100", "11111"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "4": ("10010", "10010", "10010", "11111", "00010", "00010", "00010"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
}


class Fixture:
    def __init__(self):
        self.text = ""
        self.changed = asyncio.Condition()

    def frame(self):
        background, white = b"\x34\x22\x12\x00", b"\xff\xff\xff\x00"
        pixels = bytearray(background * WIDTH * HEIGHT)
        for offset, letter in enumerate(self.text[:7]):
            for y, line in enumerate(GLYPHS.get(letter, ())):
                for x, on in enumerate(line):
                    if on == "1":
                        for dy in range(2):
                            for dx in range(2):
                                index = 4 * (
                                    (8 + 2 * y + dy) * WIDTH + 8 + offset * 12 + x * 2 + dx
                                )
                                pixels[index : index + 4] = white
        return struct.pack("!BBHHHHHi", 0, 0, 1, 0, 0, WIDTH, HEIGHT, 0) + pixels

    async def handle(self, reader, writer):
        updates = asyncio.Queue(maxsize=1)
        tasks = []
        try:
            writer.write(VERSION)
            await writer.drain()
            if await reader.readexactly(12) != VERSION:
                return
            writer.write(b"\x01\x01")
            await writer.drain()
            if await reader.readexactly(1) != b"\x01":
                return
            writer.write(bytes(4))
            await writer.drain()
            await reader.readexactly(1)
            name = b"ConsoleKit test screen"
            writer.write(
                struct.pack("!HH", WIDTH, HEIGHT)
                + PIXEL_FORMAT
                + struct.pack("!I", len(name))
                + name
            )
            await writer.drain()

            async def video():
                last = None
                while True:
                    incremental = await updates.get()
                    async with self.changed:
                        if incremental:
                            await self.changed.wait_for(lambda last=last: self.text != last)
                        last = self.text
                        frame = self.frame()
                    writer.write(frame)
                    await writer.drain()

            async def input_messages():
                lengths = {0: 19, 2: 3, 3: 9, 4: 7, 5: 5, 6: 7, 150: 9, 255: 11}
                while True:
                    kind = (await reader.readexactly(1))[0]
                    if kind not in lengths:
                        return
                    data = await reader.readexactly(lengths[kind])
                    if kind == 2:
                        count = struct.unpack_from("!H", data, 1)[0]
                        await reader.readexactly(count * 4)
                    elif kind == 3 and not updates.full():
                        updates.put_nowait(bool(data[0]))
                    elif kind == 4 and data[0]:
                        code = struct.unpack_from("!I", data, 3)[0]
                        if 32 <= code < 127:
                            async with self.changed:
                                self.text = (self.text + chr(code))[-64:]
                                self.changed.notify_all()

            tasks = [asyncio.create_task(run()) for run in (video, input_messages)]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()

    async def observe(self, reader, writer):
        try:
            async with asyncio.timeout(2):
                request = await reader.readuntil(b"\r\n\r\n")
                if not request.startswith(b"GET /text "):
                    return
                body = self.text.encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


async def main():
    import os

    fixture = Fixture()
    host = os.environ.get("FIXTURE_BIND_ADDRESS", "0.0.0.0")
    rfb = await asyncio.start_server(
        fixture.handle, host, int(os.environ.get("FIXTURE_PORT", "5900"))
    )
    health = await asyncio.start_server(
        fixture.observe, host, int(os.environ.get("FIXTURE_OBSERVE_PORT", "8080"))
    )
    async with rfb, health:
        await asyncio.gather(rfb.serve_forever(), health.serve_forever())


if __name__ == "__main__":
    asyncio.run(main())
