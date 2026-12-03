# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""A bounded TCP transport for controlled RFB fixtures."""

import asyncio

from bmc_console_kit.core.backend import Endpoint


class FixtureConnection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    async def read(self) -> bytes:
        return await self.reader.read(65536)

    async def send(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def close(self) -> bool:
        self.writer.close()
        await self.writer.wait_closed()
        return True


class FixtureBackend:
    def __init__(self, endpoint: Endpoint, credentials: dict[str, str]):
        self.endpoint = endpoint

    async def open(self) -> FixtureConnection:
        async with asyncio.timeout(6):
            return FixtureConnection(
                *await asyncio.open_connection(self.endpoint.address, self.endpoint.port)
            )
