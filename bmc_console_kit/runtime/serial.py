# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Bounded host-UART fan-out. The private native listener carries raw bytes."""

import asyncio
import time
from collections import deque
from contextlib import suppress
from datetime import UTC, datetime

from bmc_console_kit.core.backend import UncertainOpen
from bmc_console_kit.runtime.diagnostics import RuntimeFailure, backend_failure

READ = b"CKS1 R\n"
WRITE = b"CKS1 W\n"
HISTORY = b"CKS1 H\n"
PURGE = b"CKS1 D\n"
OK = b"OK\n"
CHUNK = 16384
LIMIT = 131072
PENDING_CHUNKS = LIMIT // CHUNK


class History:
    def __init__(self, seconds):
        self.seconds = seconds
        self.blocks = deque()
        self.size = 0
        self.expiry_timer = None

    def expire(self):
        self.expiry_timer = None
        self.trim()
        if self.blocks:
            self.arm_timer()

    def arm_timer(self):
        if self.expiry_timer is None:
            self.expiry_timer = asyncio.get_running_loop().call_later(
                max(0, self.blocks[0][0] - time.monotonic()), self.expire
            )

    def trim(self):
        now = time.monotonic()
        while self.blocks and (
            self.blocks[0][0] <= now or self.size > LIMIT or len(self.blocks) > 8192
        ):
            self.size -= len(self.blocks.popleft()[1])

    def append(self, data):
        if self.seconds:
            self.blocks.append((time.monotonic() + self.seconds, data))
            self.size += len(data)
            self.trim()
            if self.blocks:
                self.arm_timer()

    def snapshot(self):
        self.trim()
        return b"".join(data for _, data in self.blocks)

    def clear(self):
        if self.expiry_timer is not None:
            self.expiry_timer.cancel()
            self.expiry_timer = None
        self.blocks.clear()
        self.size = 0


class SerialHub:
    def __init__(self, session, transport, retention):
        self.session = session
        self.native = transport == "serial-raw"
        self.history = History(retention)
        self.lock = asyncio.Lock()
        self.peers = {}
        self.writer = None
        self.connection = None
        self.output_task = None

    async def output(self):
        try:
            while data := await self.connection.read():
                if not isinstance(data, bytes) or len(data) > LIMIT:
                    raise RuntimeFailure("SerialOutputLimit")
                self.session.stage = "FirstHostByte"
                for offset in range(0, len(data), CHUNK):
                    chunk = data[offset : offset + CHUNK]
                    self.history.append(chunk)
                    for peer, queue in self.peers.items():
                        if peer.is_closing():
                            continue
                        # A writable peer needs no wake-up through its queue.
                        # Keep the slow path ordered behind buffered data.
                        if queue.empty() and not peer.transport.get_write_buffer_size():
                            peer.write(chunk)
                        elif queue.qsize() < PENDING_CHUNKS:
                            queue.put_nowait(chunk)
                        else:
                            peer.transport.abort()
                # Give ready viewers a send opportunity before draining more buffered UART data.
                await asyncio.sleep(0)
        except RuntimeFailure as exc:
            self.session.report(exc.reason)
        except (EOFError, OSError):
            pass
        except Exception:  # noqa: BLE001 - redact vendor errors at the plugin boundary
            self.session.report("SerialChannelFailed")
        finally:
            for peer, queue in self.peers.items():
                if not peer.is_closing():
                    # Deliver already accepted output before closing the viewer.
                    queue.put_nowait(b"")

    async def handle(self, reader, writer, *, preflight=False):
        if len(self.session.active) >= 16:
            writer.close()
            return
        task = asyncio.current_task()
        self.session.active.add(task)
        self.session.idle.clear()
        jobs = []
        uses_upstream = False
        try:
            read_only = self.session.read_only or preflight
            if self.native:
                verb = READ if read_only else WRITE
            else:
                async with asyncio.timeout(4):
                    verb = await reader.readexactly(len(READ))
            if verb in (HISTORY, PURGE):
                if (
                    self.history.seconds
                    and self.session.safe_to_attach
                    and datetime.now(UTC) < self.session.deadline
                ):
                    if verb == PURGE:
                        self.history.clear()
                    writer.write(OK + self.history.snapshot())
                    async with asyncio.timeout(4):
                        await writer.drain()
                return
            async with self.lock:
                if not self.session.safe_to_attach or datetime.now(UTC) >= self.session.deadline:
                    return
                if verb not in (READ, WRITE) or len(self.peers) >= 8:
                    return
                if (
                    self.native
                    and self.peers
                    or verb == WRITE
                    and (read_only or self.writer is not None)
                ):
                    return
                if reader.disconnected.is_set():
                    return
                if self.connection is None:
                    self.session.diagnostic = None
                    self.session.stage = "ListenerReady"
                    try:
                        async with asyncio.timeout(10):
                            self.connection = await self.session.backend.open()
                    except (asyncio.CancelledError, TimeoutError, UncertainOpen):
                        self.session.safe_to_attach = False
                        self.session.report("UpstreamOpenUncertain")
                        raise
                    except Exception as exc:  # noqa: BLE001 - diagnostics classify vendor exceptions
                        self.session.report(backend_failure(exc))
                        return
                    uses_upstream = True
                    self.session.stage = "SerialChannelOpen"
                    self.output_task = asyncio.create_task(self.output())
                elif self.output_task.done():
                    return
                if reader.disconnected.is_set() or datetime.now(UTC) >= self.session.deadline:
                    return
                # Reserve one slot for the end-of-stream marker.
                queue = self.peers[writer] = asyncio.Queue(maxsize=PENDING_CHUNKS + 1)
                uses_upstream = True
                if verb == WRITE:
                    self.writer = writer
                self.session.attached = True
                # Only the private preflight listener acknowledges a native raw attach.
                if not self.native or preflight:
                    writer.write(OK)
                    await writer.drain()

            async def receive():
                while data := await reader.read(CHUNK):
                    if reader.disconnected.is_set():
                        return
                    if writer is self.writer:
                        async with asyncio.timeout(4):
                            await self.connection.send(data)

            async def transmit():
                while data := await queue.get():
                    writer.write(data)
                    async with asyncio.timeout(4):
                        await writer.drain()

            jobs = [
                asyncio.create_task(fn()) for fn in (receive, transmit, reader.disconnected.wait)
            ]
            remaining = max(0, (self.session.deadline - datetime.now(UTC)).total_seconds())
            done, _ = await asyncio.wait(
                jobs, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            for job in done:
                job.result()
        except RuntimeFailure as exc:
            self.session.report(exc.reason)
        except (EOFError, OSError, TimeoutError):
            pass
        except Exception:  # noqa: BLE001 - plugins can raise transport-specific errors
            self.session.report("SerialChannelFailed")
        finally:
            writer.close()
            self.session.draining.add(task)
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            if uses_upstream:
                async with self.lock:
                    self.peers.pop(writer, None)
                    if writer is self.writer:
                        self.writer = None
                    if self.connection is not None and not self.peers:
                        self.output_task.cancel()
                        await asyncio.gather(self.output_task, return_exceptions=True)
                        confirmed = False
                        with suppress(Exception):
                            async with asyncio.timeout(6):
                                confirmed = await self.connection.close()
                        if not confirmed:
                            self.session.safe_to_attach = False
                            self.session.report("UpstreamCloseUnconfirmed")
                        self.connection = None
                    self.session.attached = bool(self.peers)
            self.session.draining.discard(task)
            self.session.active.discard(task)
            if not self.session.active:
                self.session.idle.set()
