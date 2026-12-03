# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Measure rack serial decoder CPU and checked TCP receive throughput on loopback."""

import asyncio
import hashlib
import json
import time

from bmc_console_kit.backends.rfc2217 import BINARY, COM_PORT, DO, IAC, RFC2217, WILL, TelnetStream
from bmc_console_kit.core.backend import Endpoint


class ControlSink:
    def write(self, data):
        raise AssertionError("unexpected negotiation reply")

    async def drain(self):
        pass


async def loopback_burst():
    # A boot log followed by a binary block. A sequence number detects reordering.
    boot = b"probing device\r\n" * 768
    binary = bytes(range(256)) * 16
    blocks = [i.to_bytes(4, "big") + boot + binary for i in range(1024)]
    expected = hashlib.sha256(b"".join(blocks)).digest()
    wire = [block.replace(b"\xff", b"\xff\xff") for block in blocks]
    received = hashlib.sha256()
    connection = asyncio.Queue()
    async with (
        await asyncio.start_server(
            lambda r, w: connection.put_nowait((r, w)), "127.0.0.1", 0
        ) as server,
        asyncio.timeout(15),
    ):
        endpoint = Endpoint("127.0.0.1", server.sockets[0].getsockname()[1], "/", None)

        async def serve():
            reader, writer = await connection.get()
            try:
                assert await reader.readexactly(9) == bytes(
                    (IAC, WILL, BINARY, IAC, DO, BINARY, IAC, WILL, COM_PORT)
                )
                writer.write(bytes((IAC, DO, BINARY, IAC, WILL, BINARY, IAC, DO, COM_PORT)))
                for block in wire:
                    writer.write(block)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async def receive():
            stream = await RFC2217(endpoint, {}).open()
            try:
                while block := await stream.read():
                    received.update(block)
            finally:
                await stream.close()

        start = time.perf_counter()
        async with asyncio.TaskGroup() as group:
            group.create_task(serve())
            group.create_task(receive())
        elapsed = time.perf_counter() - start
    assert received.digest() == expected
    return {
        "host_bytes": sum(map(len, blocks)),
        "mib_per_second": round(sum(map(len, blocks)) / (1 << 20) / elapsed, 1),
    }


async def main():
    text = (b"host boot: initializing device\r\n" * 540)[:16384]
    binary = bytes(range(256)) * 64
    # Interleave server notifications with host bytes, as a rack server can do.
    notification = bytes.fromhex("ff fa 2c 6b 01 ff f0")
    cases = [
        ("short_line", text[:80], text[:80], 100_000),
        ("boot_log", text, text, 512),
        ("all_octets", binary.replace(b"\xff", b"\xff\xff"), binary, 512),
        ("escaped_fill", b"\xff" * 16384, b"\xff" * 8192, 512),
        ("notification_then_log", notification + text, text, 512),
    ]
    results = {}
    for name, wire, expected, calls in cases:
        stream = TelnetStream(None, ControlSink())
        start = time.process_time_ns()
        for _ in range(calls):
            assert await stream.decode(wire) == expected
        results[name] = {
            "calls": calls,
            "host_bytes": calls * len(expected),
            "cpu_ms": round((time.process_time_ns() - start) / 1e6, 3),
        }
    print(json.dumps({"decode": results, "tcp_burst": await loopback_burst()}))


if __name__ == "__main__":
    asyncio.run(main())
