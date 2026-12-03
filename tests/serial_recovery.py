# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Boot a disposable guest. Exercise its COM1 through an independently selectable backend."""

import argparse
import asyncio
import json
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from bmc_console_kit.runtime.main import Session
from bmc_console_kit.runtime.serial import OK, READ, WRITE


def build_boot_image(work, source):
    subprocess.run(["as", "--32", str(source), "-o", "boot.o"], cwd=work, check=True)
    subprocess.run(
        [
            "ld",
            "-m",
            "elf_i386",
            "-Ttext",
            "0x7c00",
            "--oformat",
            "binary",
            "-o",
            "boot.img",
            "boot.o",
        ],
        cwd=work,
        check=True,
    )


async def run(backend, source):
    with tempfile.TemporaryDirectory(prefix="ck-uart-") as directory:
        work = Path(directory)
        await asyncio.to_thread(build_boot_image, work, source)
        # QEMU creates its own PTY. The local TCP bridge owns just this character device.
        vm = await asyncio.create_subprocess_exec(
            "qemu-system-x86_64",
            "-accel",
            "tcg",
            "-m",
            "16",
            "-display",
            "none",
            "-nic",
            "none",
            "-S",
            "-qmp",
            "unix:qmp,server=on,wait=off",
            "-serial",
            "pty",
            "-monitor",
            "none",
            "-drive",
            "file=boot.img,format=raw,if=floppy,readonly=on",
            "-boot",
            "a",
            cwd=work,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        clients = set()
        processes = set()

        async def bridge(reader, writer):
            task = asyncio.current_task()
            clients.add(task)
            child = None
            pumps = []
            try:
                child = await asyncio.create_subprocess_exec(
                    "socat",
                    "STDIO",
                    "FILE:" + device + ",rawer",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                )
                processes.add(child)

                async def copy(r, w):
                    while data := await r.read(16384):
                        w.write(data)
                        await w.drain()

                pumps = [
                    asyncio.create_task(copy(reader, child.stdin)),
                    asyncio.create_task(copy(child.stdout, writer)),
                ]
                await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            finally:
                writer.close()
                for pump in pumps:
                    pump.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
                if child is not None:
                    if child.returncode is None:
                        child.terminate()
                    await child.wait()
                    processes.discard(child)
                clients.discard(task)

        try:
            async with asyncio.timeout(25):
                line = await vm.stdout.readline()
                device = next(w.decode() for w in line.split() if w.startswith(b"/dev/pts/"))
                qr, qw = await asyncio.open_unix_connection(str(work / "qmp"))
                await qr.readline()

                async def qmp(command):
                    qw.write(json.dumps({"execute": command}).encode() + b"\n")
                    await qw.drain()
                    while "return" not in json.loads(await qr.readline()):
                        pass

                await qmp("qmp_capabilities")
                async with await asyncio.start_server(bridge, "127.0.0.1", 0) as upstream:
                    s = Session(
                        {
                            "consoleType": "Serial",
                            "backend": backend,
                            "accessMode": "ReadWrite",
                            "expiresAt": (datetime.now(UTC) + timedelta(seconds=25)).isoformat(),
                            "endpoint": {
                                "address": "127.0.0.1",
                                "port": upstream.sockets[0].getsockname()[1],
                                "path": "/",
                                "server_name": None,
                            },
                        },
                        {},
                    )
                    listener = await s.listen("127.0.0.1", 0)
                    viewers = []
                    try:
                        port = listener.sockets[0].getsockname()[1]

                        async def open_viewer(verb):
                            r, w = await asyncio.open_connection("127.0.0.1", port)
                            viewers.append(w)
                            w.write(verb)
                            await w.drain()
                            assert await r.readline() == OK
                            return r, w

                        observer, ow = await open_viewer(READ)
                        active, aw = await open_viewer(WRITE)
                        # QEMU polls its PTY for a newly opened slave once a second.
                        await asyncio.sleep(1.5)
                        await qmp("cont")
                        print("QEMU running with two authorized attachments", flush=True)
                        await asyncio.wait_for(active.readuntil(b"10s\r\n"), 5)
                        print("Boot marker received", flush=True)
                        await observer.readuntil(b"10s\r\n")
                        ow.write(b"X")
                        await ow.drain()
                        try:
                            await asyncio.wait_for(active.read(1), 0.15)
                        except TimeoutError:
                            pass
                        else:
                            raise AssertionError("observer interrupted the guest")
                        aw.write(b"!")
                        await aw.drain()
                        await asyncio.wait_for(active.readuntil(b"RECOVERY\r\n"), 4)
                        print("Countdown interrupted", flush=True)
                        await observer.readuntil(b"RECOVERY\r\n")
                        aw.close()
                        while s.serial.writer:
                            await asyncio.sleep(0.01)
                        r, w = await open_viewer(WRITE)
                        payload = b"\x03\r\x00\xff"
                        w.write(payload)
                        await w.drain()
                        assert await r.readexactly(len(payload)) == payload
                        w.close()
                        ow.close()
                        await s.idle.wait()
                        assert s.safe_to_attach
                    finally:
                        for viewer in viewers:
                            viewer.close()
                        listener.close()
                        await s.stop_connections()
                        await listener.wait_closed()
                qw.close()
                await qw.wait_closed()
        finally:
            for t in tuple(clients):
                t.cancel()
            await asyncio.gather(*tuple(clients), return_exceptions=True)
            if vm.returncode is None:
                vm.terminate()
            await vm.wait()
        print(
            "PASS QEMU COM1 boot, read-only observation, countdown interrupt, reconnect and exact bytes"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", default="serial-tcp")
    parser.add_argument(
        "--boot-source", type=Path, default=Path(__file__).with_name("fixtures") / "serial-boot.S"
    )
    args = parser.parse_args()
    asyncio.run(run(args.backend, args.boot_source.resolve()))
