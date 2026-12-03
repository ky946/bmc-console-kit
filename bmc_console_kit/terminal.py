# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""POSIX local terminal attachment over a verified, same-origin WebSocket."""

import asyncio
import os
import signal
import stat
import sys
import termios
import tty
from contextlib import contextmanager
from urllib.parse import urlsplit

from websockets.exceptions import WebSocketException

from bmc_console_kit.client import https_origin
from bmc_console_kit.core.websocket import DirectConnect


@contextmanager
def raw_terminal(fd):
    if not os.isatty(fd):
        raise ValueError("attach requires a terminal")
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


async def fd_ready(fd, *, writing=False):
    loop = asyncio.get_running_loop()
    wait = loop.create_future()
    add, remove = (
        (loop.add_writer, loop.remove_writer) if writing else (loop.add_reader, loop.remove_reader)
    )

    def ready():
        if not wait.done():
            wait.set_result(None)

    add(fd, ready)
    try:
        await wait
    finally:
        remove(fd)


async def write_output(fd, data, *, regular_file):
    view = memoryview(data)
    while view:
        if regular_file:
            count = await asyncio.to_thread(os.write, fd, view)
        else:
            try:
                count = os.write(fd, view)
            except BlockingIOError:
                await fd_ready(fd, writing=True)
                continue
        view = view[count:]


async def attach(origin, identity, tls, ticket):
    origin = https_origin(origin)
    path = urlsplit(ticket.get("websocketPath", ""))
    if path.scheme or path.netloc or path.path != "/serial" or not path.query or path.fragment:
        raise ValueError("expected a serial session ticket")
    url = "wss://" + urlsplit(origin).netloc + path.geturl()
    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    if not os.isatty(stdin):
        raise ValueError("attach requires a terminal")

    async def send(ws):
        while True:
            await fd_ready(stdin)
            try:
                data = os.read(stdin, 4096)
            except BlockingIOError:
                continue
            if not data:
                return
            before, detach, _ = data.partition(b"\x1d")
            if before and ticket["accessMode"] == "ReadWrite":
                await ws.send(before)
            if detach:
                return

    async def receive(ws):
        regular = stat.S_ISREG(os.fstat(stdout).st_mode)
        blocking = os.get_blocking(stdout)
        try:
            if not regular:
                os.set_blocking(stdout, False)
            async for data in ws:
                if not isinstance(data, bytes):
                    return
                await write_output(stdout, data, regular_file=regular)
        finally:
            if not regular:
                os.set_blocking(stdout, blocking)

    try:
        async with DirectConnect(
            url,
            ssl=tls,
            origin=origin,
            additional_headers={"Authorization": "Bearer " + identity},
            proxy=None,
            compression=None,
            subprotocols=["binary"],
            max_size=131072,
        ) as ws:
            with raw_terminal(stdin):
                loop = asyncio.get_running_loop()
                stopped = asyncio.Event()
                handlers = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM)}
                for s in handlers:
                    loop.add_signal_handler(s, stopped.set)
                tasks = [
                    asyncio.create_task(coro) for coro in (send(ws), receive(ws), stopped.wait())
                ]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    for s, handler in handlers.items():
                        loop.remove_signal_handler(s)
                        signal.signal(s, handler)
    except WebSocketException:
        raise RuntimeError("serial attachment failed") from None
