# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Standalone RMCP+ interoperability gate inside a disposable network namespace."""

import asyncio
import os
import pty
import secrets
import socket
import tempfile
import tty
from pathlib import Path

from bmc_console_kit.backends.sol import IPMISOL
from bmc_console_kit.core.backend import Endpoint
from bmc_console_kit.runtime.diagnostics import RuntimeFailure


async def main():
    with tempfile.TemporaryDirectory(prefix="ck-sol-") as directory:
        d = Path(directory)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.bind(("127.0.0.1", 0))
            port = udp.getsockname()[1]
        master, slave = pty.openpty()
        tty.setraw(slave)
        password = secrets.token_hex(8)
        (d / "lan.conf").write_text(
            f'name "cksol"\nset_working_mc 0x20\nstartlan 1\n addr 127.0.0.1 {port}\n'
            " priv_limit admin\n guid a123456789abcdefa123456789abcdef\nendlan\n"
            f'sol "{os.ttyname(slave)}" 115200\n'
            f'user 2 true "tester" "{password}" admin 10 none md5 straight\n'
        )
        (d / "mc.emu").write_text(
            "mc_setbmc 0x20\nmc_add 0x20 0 no-device-sdrs 0x23 9 8 0x9f 0x1291 0xf02\nmc_enable 0x20\n"
        )
        sim = await asyncio.create_subprocess_exec(
            "ipmi_sim",
            "-n",
            "-p",
            "-s",
            directory,
            "-c",
            str(d / "lan.conf"),
            "-f",
            str(d / "mc.emu"),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.sleep(0.5)
            if sim.returncode is not None:
                raise RuntimeError("SOL simulator failed to start")

            async def configure(cipher, *cmd):
                p = await asyncio.create_subprocess_exec(
                    "ipmitool",
                    "-I",
                    "lanplus",
                    "-H",
                    "127.0.0.1",
                    "-p",
                    str(port),
                    "-U",
                    "tester",
                    "-E",
                    "-C",
                    cipher,
                    "-N",
                    "1",
                    "-R",
                    "1",
                    *cmd,
                    env={**os.environ, "IPMI_PASSWORD": password},
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                return await p.wait()

            for cipher in ("17", "3"):
                if await configure(cipher, "mc", "info") == 0:
                    break
            else:
                raise RuntimeError("simulator RMCP+ login failed")
            # OpenIPMI provisions payload access from its in-memory user table.
            print("Simulator negotiated explicit encrypted cipher suite " + cipher, flush=True)
            adapter = IPMISOL(
                Endpoint("127.0.0.1", port, "/cipher/" + cipher, None),
                {"username": "tester", "password": password},
            )
            async with asyncio.timeout(25):
                connection = await adapter.open()
                try:
                    os.write(master, b"BOOT\r\n")
                    received = b""
                    while len(received) < 6:
                        chunk = await connection.read()
                        if not chunk:
                            raise RuntimeError("unexpected SOL closure")
                        received += chunk
                    assert received == b"BOOT\r\n"
                    await connection.send(b"\x03GO\r")
                    await connection.send(b"~B\n~.\r~~")
                    loop = asyncio.get_running_loop()
                    ready = asyncio.Event()
                    loop.add_reader(master, ready.set)
                    try:
                        await ready.wait()
                        expected = b"\x03GO\r~B\n~.\r~~"
                        result = b""
                        while len(result) < len(expected):
                            await ready.wait()
                            ready.clear()
                            result += os.read(master, 64)
                        assert result == expected
                    finally:
                        loop.remove_reader(master)
                    try:
                        other = await adapter.open()
                    except RuntimeFailure as exc:
                        assert str(exc) == "SerialChannelBusy", type(exc).__name__
                    else:
                        await other.close()
                        raise AssertionError("second SOL client stole the first session")
                finally:
                    confirmed = await connection.close()
                    if not confirmed:
                        raise RuntimeError("SOL cleanup unconfirmed")
                reopened = await adapter.open()
                assert await reopened.close()
                crashed = await adapter.open()
                crashed.process.kill()
                await crashed.process.wait()
                assert not await crashed.close()
            print(
                "PASS real IPMI SOL with an emulated BMC, exact UART bytes, busy refusal, cleanup, reopen and unconfirmed client crash"
            )
        finally:
            if sim.returncode is None:
                sim.terminate()
            await sim.wait()
            os.close(master)
            os.close(slave)


if __name__ == "__main__":
    asyncio.run(main())
