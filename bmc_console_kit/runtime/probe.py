# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Read-only preflight through the same runtime used by a real viewer."""

import asyncio
import struct

from bmc_console_kit.runtime.diagnostics import RuntimeFailure
from bmc_console_kit.runtime.main import Session
from bmc_console_kit.runtime.rfb import VERSION
from bmc_console_kit.runtime.serial import OK, READ


async def first_frame(reader, writer):
    if await reader.readexactly(12) != VERSION:
        raise RuntimeFailure("KVMHandshakeFailed")
    writer.write(VERSION)
    await writer.drain()
    if await reader.readexactly(2) != b"\x01\x01":
        raise RuntimeFailure("KVMHandshakeFailed")
    writer.write(b"\x01")
    await writer.drain()
    if await reader.readexactly(4) != bytes(4):
        raise RuntimeFailure("KVMHandshakeFailed")
    writer.write(b"\x01")
    await writer.drain()
    init = await reader.readexactly(24)
    width, height = struct.unpack_from("!HH", init)
    bits = init[4]
    name_length = struct.unpack_from("!I", init, 20)[0]
    if not (1 <= width <= 4096 and 1 <= height <= 4096 and bits in (8, 16, 32)):
        raise RuntimeFailure("FramebufferUnsupported")
    if name_length > 4096:
        raise RuntimeFailure("FramebufferUnsupported")
    await reader.readexactly(name_length)
    writer.write(struct.pack("!BBHi", 2, 0, 1, 0))
    writer.write(struct.pack("!BBHHHH", 3, 0, 0, 0, width, height))
    await writer.drain()
    try:
        async with asyncio.timeout(5):
            message, _, count = struct.unpack("!BBH", await reader.readexactly(4))
            if message != 0 or not count:
                raise RuntimeFailure("FramebufferUnsupported")
            x, y, w, h, encoding = struct.unpack("!HHHHi", await reader.readexactly(12))
            if encoding != 0 or not w or not h or x + w > width or y + h > height:
                raise RuntimeFailure("FramebufferUnsupported")
            remaining = w * h * (bits // 8)
            while remaining:
                size = min(65536, remaining)
                await reader.readexactly(size)
                remaining -= size
    except (EOFError, TimeoutError) as error:
        raise RuntimeFailure("FramebufferUnavailable") from error


async def probe(session: Session) -> dict:
    if session.active or not session.safe_to_attach:
        raise RuntimeFailure("RuntimeUnavailable")
    server = await session.listen("127.0.0.1", 0, preflight=True)
    writer = None
    reason = "FramebufferReceived"
    try:
        async with asyncio.timeout(18):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", server.sockets[0].getsockname()[1]
            )
            if session.serial:
                if not session.serial.native:
                    writer.write(READ)
                    await writer.drain()
                if await reader.readexactly(len(OK)) != OK:
                    raise RuntimeFailure("SerialChannelFailed")
                try:
                    async with asyncio.timeout(3):
                        await reader.readexactly(1)
                    reason = "FirstHostByte"
                except TimeoutError:
                    reason = "QuietUART"
            else:
                await first_frame(reader, writer)
    except RuntimeFailure as error:
        reason = error.reason
    except (EOFError, OSError, TimeoutError):
        reason = "SerialChannelFailed" if session.serial else "KVMHandshakeFailed"
    finally:
        server.close()
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(12):
                    await session.idle.wait()
            except TimeoutError:
                await session.stop_connections()
        await server.wait_closed()
    if reason != "FramebufferReceived" and session.diagnostic:
        reason = session.diagnostic
    return {
        "reason": reason,
        "cleanupConfirmed": session.safe_to_attach,
        "ok": reason in ("FramebufferReceived", "FirstHostByte", "QuietUART")
        and session.safe_to_attach,
    }
