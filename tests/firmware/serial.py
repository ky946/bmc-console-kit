# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Pinned upstream Romulus host-console acceptance via its SSH and obmc-console services."""

import argparse
import asyncio
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncssh

from bmc_console_kit.runtime.main import Session
from bmc_console_kit.runtime.serial import OK, READ, WRITE
from tests.serial_recovery import build_boot_image

SOURCE = (
    "https://jenkins.openbmc.org/job/latest-master/label=docker-builder,target=romulus/"
    "1802/artifact/openbmc/build/tmp/deploy/images/romulus/obmc-phosphor-image-romulus.static.mtd"
)
SHA256 = "4123fe635a9e02b2988769da185503d4bc4b847a6f29325c62bdafaf94e4384b"


def prepare(cache, work):
    cache.mkdir(parents=True, exist_ok=True)
    image = cache / "romulus.mtd"
    if not image.exists():
        with tempfile.NamedTemporaryFile(dir=cache) as download:
            subprocess.run(
                [
                    "curl",
                    "--fail",
                    "--location",
                    "--silent",
                    "--show-error",
                    "--max-time",
                    "120",
                    "--max-filesize",
                    str(32 << 20),
                    "-o",
                    download.name,
                    SOURCE,
                ],
                check=True,
            )
            if hashlib.file_digest(download, "sha256").hexdigest() != SHA256:
                raise ValueError("firmware digest mismatch")
            shutil.copyfile(download.name, image)
    with image.open("rb") as fp:
        if hashlib.file_digest(fp, "sha256").hexdigest() != SHA256:
            raise ValueError("firmware digest mismatch")
    shutil.copyfile(image, work / "flash.mtd")


async def exercise(cache, credentials, qemu):
    key = asyncssh.generate_private_key("ssh-ed25519")
    user = (credentials / "username").read_text()
    password = (credentials / "password").read_bytes()
    if not user.isalnum() or not password or not all(32 <= x < 127 for x in password):
        raise ValueError("invalid test credentials")
    with tempfile.TemporaryDirectory(prefix="ck-host-uart-") as tmp:
        work = Path(tmp)
        await asyncio.to_thread(prepare, cache, work)
        await asyncio.to_thread(
            build_boot_image, work, Path(__file__).resolve().parents[1] / "fixtures/serial-boot.S"
        )
        guest = None
        stream_port = 18446
        proc = await asyncio.create_subprocess_exec(
            qemu,
            "-M",
            "romulus-bmc",
            "-drive",
            "file=flash.mtd,if=mtd,format=raw,snapshot=on",
            "-no-reboot",
            "-watchdog-action",
            "none",
            "-display",
            "none",
            "-monitor",
            "none",
            "-nic",
            f"user,hostfwd=tcp:127.0.0.1:{stream_port}-:6222",
            "-serial",
            "unix:admin.sock,server=on,wait=off,logfile=boot.log",
            "-serial",
            "unix:host.sock,server=on,wait=off",
            cwd=work,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(230):
                while (
                    not (work / "boot.log").exists()
                    or b"romulus login:" not in (work / "boot.log").read_bytes()[-65536:]
                ):
                    if proc.returncode is not None:
                        raise RuntimeError("emulator exited")
                    await asyncio.sleep(1)
            admin, aw = await asyncio.open_unix_connection(str(work / "admin.sock"))

            async def send(cmd, marker):
                aw.write(cmd + b"\n")
                await aw.drain()
                return await asyncio.wait_for(admin.readuntil(marker), 50)

            await send(b"", b"login:")
            await send(user.encode(), b"Password:")
            await send(password, b"# ")

            async def command(cmd):
                await send(
                    ("(" + cmd + "); printf 'CK_CMD_%s:%s\\n' FIN $?").encode(), b"CK_CMD_FIN:"
                )
                if not (await admin.readline()).strip() == b"0":
                    raise RuntimeError("guest console fixture setup failed")

            forced = (
                'command="/bin/obmc-console-client -i ckserial",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty '
                + key.export_public_key().decode().strip()
            )
            await command(
                "mkdir -p ~/.ssh && chmod 700 ~/.ssh && echo "
                + shlex.quote(forced)
                + " >>~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
            )
            # A shipped console instance can already own UART1. Two servers reading
            # the same UART split the boot bytes. Isolate it in this disposable boot.
            await command("systemctl stop obmc-console@ttyVUART0.service")
            await command('test -z "$(fuser /dev/ttyS0 2>/dev/null)"')
            await command(
                "touch /tmp/ck-console.conf; obmc-console-server -c /tmp/ck-console.conf -i ckserial /dev/ttyS0 </dev/null >/tmp/ck-serial.log 2>&1 &"
            )
            await asyncio.sleep(1)
            check = await send(
                b"cat /tmp/ck-serial.log; grep ckserial /proc/net/unix; printf 'CHECK_%s\\n' END",
                b"CHECK_END",
            )
            if b"@obmc-console.ckserial" not in check:
                raise RuntimeError(
                    "firmware console socket unavailable: " + check[-700:].decode(errors="replace")
                )
            await command("dropbearkey -t rsa -s 2048 -f /tmp/ck-ssh.key >/dev/null 2>&1")
            await command(
                "dropbear -F -E -s -r /tmp/ck-ssh.key -p 6222 </dev/null >/tmp/ck-daemon.log 2>&1 &"
            )
            await send(
                b"printf 'CK_KEY_%s\\n' BEGIN; dropbearkey -y -f /tmp/ck-ssh.key; printf 'CK_KEY_%s\\n' END",
                b"CK_KEY_BEGIN\r\n",
            )
            info = await asyncio.wait_for(admin.readuntil(b"CK_KEY_END"), 5)
            public = re.search(rb"ssh-rsa [A-Za-z0-9+/=]+", info)
            if not public:
                raise RuntimeError(
                    "firmware public host key unavailable: " + info[:320].decode(errors="replace")
                )
            credentials_ssh = {
                "username": user,
                "ssh-key": key.export_private_key().decode(),
                "known_hosts": f"[127.0.0.1]:{stream_port} " + public.group().decode(),
            }
            s = Session(
                {
                    "accessMode": "ReadWrite",
                    "consoleType": "Serial",
                    "backend": "openbmc-ssh",
                    "expiresAt": (datetime.now(UTC) + timedelta(seconds=25)).isoformat(),
                    "endpoint": {
                        "address": "127.0.0.1",
                        "port": stream_port,
                        "path": "/",
                        "server_name": None,
                    },
                },
                credentials_ssh,
            )
            listener = await s.listen("127.0.0.1", 0)
            peers = []

            async def attach(role):
                r, w = await asyncio.open_connection(
                    "127.0.0.1", listener.sockets[0].getsockname()[1]
                )
                peers.append(w)
                w.write(role)
                await w.drain()
                if await r.readline() != OK:
                    raise RuntimeError(s.diagnostic or "firmware channel refused")
                return r, w

            try:
                async with asyncio.timeout(40):
                    observer, ow = await attach(READ)
                    viewer, vw = await attach(WRITE)
                    # Connect COM1 directly to the firmware UART. The guest itself
                    # chooses between a normal boot and the recovery prompt.
                    guest = await asyncio.create_subprocess_exec(
                        "qemu-system-x86_64",
                        "-accel",
                        "tcg",
                        "-m",
                        "16",
                        "-display",
                        "none",
                        "-monitor",
                        "none",
                        "-nic",
                        "none",
                        "-serial",
                        "unix:host.sock",
                        "-drive",
                        "file=boot.img,format=raw,if=floppy,readonly=on",
                        "-boot",
                        "a",
                        cwd=work,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(viewer.readuntil(b"10s\r\n"), 6)
                    await observer.readuntil(b"10s\r\n")
                    ow.write(b"\x1b[0n")
                    await ow.drain()
                    try:
                        await asyncio.wait_for(viewer.read(1), 0.25)
                    except TimeoutError:
                        pass
                    else:
                        raise RuntimeError("observer input interrupted the recovery guest")
                    vw.write(b"\x03")
                    await vw.drain()
                    await asyncio.wait_for(viewer.readuntil(b"RECOVERY\r\n"), 4)
                    await observer.readuntil(b"RECOVERY\r\n")
                    # Disconnect after the first chunk of a paste is acknowledged by the guest.
                    vw.write(b"partial")
                    await vw.drain()
                    assert await viewer.readexactly(7) == b"partial"
                    vw.close()
                    while s.serial.writer:
                        await asyncio.sleep(0.02)
                    viewer, vw = await attach(WRITE)
                    vw.write(b"resume\r")
                    await vw.drain()
                    assert await viewer.readexactly(7) == b"resume\r"
                    # The first seven bytes after reconnect must belong to the new writer.
                    assert await viewer.read(1) == b""
                    assert await asyncio.wait_for(observer.read(), 2) == b"partialresume\r"
                    await s.idle.wait()
                    assert s.safe_to_attach and not s.serial.peers and s.serial.connection is None
                    print(
                        "PASS pinned OpenBMC host UART, verified SSH peer, recovery input, observation, interrupted paste, expiry and cleanup",
                        flush=True,
                    )
            finally:
                for w in peers:
                    w.close()
                listener.close()
                await s.stop_connections()
                await listener.wait_closed()
                aw.close()
        finally:
            if guest is not None and guest.returncode is None:
                guest.terminate()
                await guest.wait()
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--credentials-directory", type=Path, required=True)
    p.add_argument("--cache", type=Path, default=Path("artifacts/openbmc"))
    args = p.parse_args()
    asyncio.run(
        exercise(
            args.cache.resolve(),
            args.credentials_directory,
            os.environ.get("QEMU_SYSTEM_ARM", "qemu-system-arm"),
        )
    )


if __name__ == "__main__":
    main()
