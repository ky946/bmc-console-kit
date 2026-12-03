# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Encrypted IPMI SOL with a dedicated ipmitool process for each attachment."""

import asyncio
import os

from bmc_console_kit.core.backend import UncertainOpen
from bmc_console_kit.runtime.diagnostics import RuntimeFailure


class SOLConnection:
    def __init__(self, process):
        self.process = process
        self.line_start = True
        self.failure = None
        self.errors = asyncio.create_task(self.read_status())

    async def read_status(self):
        # ipmitool reports some deactivation failures on stderr with exit status zero.
        # Retain only the classification. Do not forward client messages to the UART.
        async for line in self.process.stderr:
            if line.startswith(b"tcgetattr:") or b"already de-activated" in line:
                continue
            if b"already active on another session" in line:
                self.failure = "SerialChannelBusy"
            elif b"RAKP 2 HMAC is invalid" in line or b"unauthorized user name" in line:
                self.failure = "BMCAuthenticationFailed"
            elif not self.failure:
                self.failure = "UpstreamCloseUnconfirmed"

    async def read(self):
        return await self.process.stdout.read(16384)

    async def send(self, data):
        # ipmitool interprets a line-initial tilde, including across write boundaries.
        escaped = bytearray()
        for value in data:
            if self.line_start and value == ord("~"):
                escaped.append(value)
            escaped.append(value)
            self.line_start = value in (10, 13)
        self.process.stdin.write(escaped)
        await self.process.stdin.drain()

    async def close(self):
        self.process.stdin.close()

        async def discard_output():
            # asyncio can wait for the pipe transport to close even after the
            # child has exited. Drain without accumulating terminal output.
            while await self.process.stdout.read(16384):
                pass

        discard = asyncio.create_task(discard_output())
        try:
            async with asyncio.timeout(5):
                await self.process.wait()
        finally:
            if self.process.returncode is None:
                self.process.kill()
                await self.process.wait()
            await asyncio.gather(discard, self.errors)
        return self.process.returncode == 0 and self.failure is None


class IPMISOL:
    def __init__(self, endpoint, credentials):
        if endpoint.path not in ("/", "/cipher/17", "/cipher/3"):
            raise ValueError("unapproved RMCP+ cipher suite")
        self.cipher = "3" if endpoint.path == "/cipher/3" else "17"
        self.host = endpoint.address
        self.port = endpoint.port
        self.user = credentials["username"]
        self.password = credentials["password"]

    async def open(self):
        process = await asyncio.create_subprocess_exec(
            "stdbuf",
            "-o0",
            "ipmitool",
            "-I",
            "lanplus",
            "-C",
            self.cipher,
            "-H",
            self.host,
            "-p",
            str(self.port),
            "-U",
            self.user,
            "-E",
            "-N",
            "1",
            "-R",
            "2",
            "sol",
            "activate",
            env={"PATH": os.environ["PATH"], "LC_ALL": "C", "IPMI_PASSWORD": self.password},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        connection = SOLConnection(process)
        try:
            if await process.stdout.readline() == b"[SOL Session operational.  Use ~? for help]\n":
                return connection
        except BaseException:
            await connection.close()
            raise
        await connection.close()
        if connection.failure in ("SerialChannelBusy", "BMCAuthenticationFailed"):
            raise RuntimeFailure(connection.failure)
        raise UncertainOpen()
