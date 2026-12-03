# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Qualify binary data mode against pySerial's independent RFC 2217 server."""

import asyncio

import serial
from serial.rfc2217 import PortManager

from bmc_console_kit.backends.rfc2217 import RFC2217
from bmc_console_kit.core.backend import Endpoint


async def main():
    async def rack(reader, writer):
        with serial.serial_for_url("loop://", timeout=0) as port:
            try:
                manager = PortManager(port, writer)
                while block := await reader.read(4096):
                    host_data = b"".join(manager.filter(block))
                    port.write(host_data)
                    writer.write(b"".join(manager.escape(port.read(port.in_waiting))))
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

    async with await asyncio.start_server(rack, "127.0.0.1", 0) as server:
        endpoint = Endpoint("127.0.0.1", server.sockets[0].getsockname()[1], "/", None)
        backend = RFC2217(endpoint, {})
        async with asyncio.timeout(12):
            for _ in range(2):
                stream = await backend.open()
                try:
                    message = bytes(range(256))
                    await stream.send(message)
                    received = b""
                    while len(received) < len(message):
                        block = await stream.read()
                        if not block:
                            raise RuntimeError("unexpected EOF from serial server")
                        received += block
                    assert received == message
                finally:
                    assert await stream.close()
    print("PASS pySerial RFC 2217 server, all 256 octets and reconnect")


if __name__ == "__main__":
    asyncio.run(main())
