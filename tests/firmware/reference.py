# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Boot and qualify the pinned OpenBMC reference with a disposable host surrogate."""

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import tempfile
from functools import partial
from pathlib import Path

import httpx

from tests.firmware.run import run
from tests.fixtures.rfb_server import Fixture

SOURCE = (
    "https://jenkins.openbmc.org/job/latest-master/"
    "label=docker-builder,target=bletchley/1802/artifact/openbmc/build/tmp/deploy/images/"
    "bletchley/obmc-phosphor-image-bletchley-20261122025045.static.mtd"
)
SHA256 = "ec34ba2dcad21552ec6f673a01315b19d44f8ec677f4bcb017c031d2521f2426"
FLASH_SIZE = 128 << 20
KVM_PORT = 15900
HTTPS_PORT = 18445
OBSERVE_PORT = 18083
RELAY = Path(__file__).with_name("relay") / "main.go"


def command(*args, **options):
    subprocess.run(
        args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options
    )


def prepare_image(cache: Path, flash: Path):
    cache.mkdir(parents=True, exist_ok=True)
    image = cache / "bletchley-1802.mtd"
    if not image.exists():
        fd, temp = tempfile.mkstemp(dir=cache)
        os.close(fd)
        try:
            subprocess.run(
                [
                    "curl",
                    "--fail",
                    "--location",
                    "--silent",
                    "--show-error",
                    "--connect-timeout",
                    "8",
                    "--max-time",
                    "120",
                    "--max-filesize",
                    str(FLASH_SIZE),
                    "--output",
                    temp,
                    SOURCE,
                ],
                check=True,
            )
            with open(temp, "rb") as data:
                if hashlib.file_digest(data, "sha256").hexdigest() != SHA256:
                    raise ValueError("OpenBMC artifact pin mismatch")
            Path(temp).replace(image)
        finally:
            Path(temp).unlink(missing_ok=True)
    with image.open("rb") as data:
        if hashlib.file_digest(data, "sha256").hexdigest() != SHA256:
            raise ValueError("cached OpenBMC artifact pin mismatch")
    with image.open("rb") as data, flash.open("wb") as target:
        shutil.copyfileobj(data, target)
        remaining = FLASH_SIZE - target.tell()
        padding = bytes([255]) * (1 << 20)
        while remaining > 0:
            size = min(remaining, len(padding))
            target.write(padding[:size])
            remaining -= size


def prepare_tls(directory: Path) -> bytes:
    command(
        "openssl",
        "req",
        "-x509",
        "-nodes",
        "-newkey",
        "rsa:2048",
        "-days",
        "5",
        "-subj",
        "/CN=ConsoleKit emulator CA",
        "-keyout",
        "ca.key",
        "-out",
        "ca.crt",
        cwd=directory,
    )
    command(
        "openssl",
        "req",
        "-nodes",
        "-newkey",
        "rsa:2048",
        "-subj",
        "/CN=bletchley",
        "-keyout",
        "guest.key",
        "-out",
        "guest.csr",
        cwd=directory,
    )
    (directory / "guest.ext").write_text(
        "subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n"
    )
    command(
        "openssl",
        "x509",
        "-req",
        "-in",
        "guest.csr",
        "-CA",
        "ca.crt",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-days",
        "4",
        "-extfile",
        "guest.ext",
        "-out",
        "guest.crt",
        cwd=directory,
    )
    return (directory / "guest.key").read_bytes() + (directory / "guest.crt").read_bytes()


async def publish(_reader, writer, payload):
    try:
        async with asyncio.timeout(15):
            writer.write(payload)
            await writer.drain()
    finally:
        writer.close()


async def wait_boot(directory, process):
    async with asyncio.timeout(180):
        while process.returncode is None:
            log = directory / "boot.log"
            if log.exists() and b"bletchley login:" in log.read_bytes()[-65536:]:
                return
            await asyncio.sleep(1)
    raise RuntimeError("QEMU exited before firmware login")


async def configure_guest(directory, username, password, cert_port, relay_port):
    reader, writer = await asyncio.open_unix_connection(str(directory / "serial.sock"))

    async def send(data, prompt, limit=20):
        writer.write(data + b"\n")
        await writer.drain()
        async with asyncio.timeout(limit):
            await reader.readuntil(prompt)

    try:
        await send(b"", b"login:")
        await send(username, b"Password:")
        await send(password, b"# ")
        cmd = (
            "(set -e; "
            f"nc 10.0.2.2 {cert_port} </dev/null > /tmp/ck-server.pem; "
            f"nc 10.0.2.2 {relay_port} </dev/null > /tmp/ck-relay; "
            "test -s /tmp/ck-server.pem; test -s /tmp/ck-relay; "
            "cat /tmp/ck-server.pem > /etc/ssl/certs/https/server.pem; "
            "chmod 600 /etc/ssl/certs/https/server.pem; rm /tmp/ck-server.pem; "
            "systemctl stop obmc-ikvm.service 2>/dev/null || true; "
            "chmod 700 /tmp/ck-relay; /tmp/ck-relay </dev/null > /tmp/ck-relay.log 2>&1 & "
            "systemctl restart bmcweb; "
            "); printf 'CK_%s:%s\\n' SETUP $?"
        )
        await send(cmd.encode(), b"CK_SETUP:0", limit=90)
    finally:
        writer.close()
        await writer.wait_closed()


async def wait_redfish(ca: Path):
    tls = ssl.create_default_context(cafile=str(ca))
    url = f"https://127.0.0.1:{HTTPS_PORT}/redfish/v1/"
    async with (
        asyncio.timeout(65),
        httpx.AsyncClient(verify=tls, trust_env=False, timeout=4) as client,
    ):
        while True:
            try:
                reply = await client.get(url)
                if reply.status_code in (200, 401, 403):
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(2)


async def qualify(cache, credentials, qemu):
    username, password = [(credentials / file).read_bytes() for file in ("username", "password")]
    if any(
        not data or len(data) > 128 or any(c < 32 or c > 126 for c in data)
        for data in (username, password)
    ):
        raise ValueError("reference credentials need single printable values with no line endings")

    with tempfile.TemporaryDirectory(prefix="ck-openbmc-") as work:
        directory = Path(work)
        prepare_image(cache, directory / "flash.mtd")
        print("Verified pinned OpenBMC firmware, booting reference guest", flush=True)
        certificate = prepare_tls(directory)
        relay_file = directory / "relay"
        command(
            "go",
            "build",
            "-trimpath",
            "-ldflags=-s -w",
            "-o",
            str(relay_file),
            str(RELAY),
            env={**os.environ, "CGO_ENABLED": "0", "GOOS": "linux", "GOARCH": "arm", "GOARM": "6"},
        )
        fixture = Fixture()
        rfb = await asyncio.start_server(fixture.handle, "127.0.0.1", KVM_PORT)
        observe = await asyncio.start_server(fixture.observe, "127.0.0.1", OBSERVE_PORT)
        cert = await asyncio.start_server(partial(publish, payload=certificate), "127.0.0.1", 0)
        relay = await asyncio.start_server(
            partial(publish, payload=relay_file.read_bytes()), "127.0.0.1", 0
        )
        async with rfb, observe, cert, relay:
            with (directory / "qemu.log").open("wb") as log:
                process = await asyncio.create_subprocess_exec(
                    qemu,
                    "-M",
                    "bletchley-bmc",
                    "-drive",
                    "file=flash.mtd,if=mtd,format=raw,snapshot=on",
                    "-watchdog-action",
                    "none",
                    "-no-reboot",
                    "-nic",
                    f"user,hostfwd=tcp:127.0.0.1:{HTTPS_PORT}-:443",
                    "-display",
                    "none",
                    "-monitor",
                    "none",
                    "-serial",
                    "unix:serial.sock,server=on,wait=off,logfile=boot.log",
                    cwd=directory,
                    stdout=log,
                    stderr=log,
                )
                try:
                    await wait_boot(directory, process)
                    await configure_guest(
                        directory,
                        username,
                        password,
                        cert.sockets[0].getsockname()[1],
                        relay.sockets[0].getsockname()[1],
                    )
                    cert.close()
                    relay.close()
                    await wait_redfish(directory / "ca.crt")
                    profile = directory / "emulator.yaml"
                    profile.write_text(
                        json.dumps(
                            {
                                "endpoint": f"https://127.0.0.1:{HTTPS_PORT}/kvm/0",
                                "credentialsDirectory": str(credentials),
                                "caFile": "ca.crt",
                                "inputCheck": {
                                    "value": "KIT42",
                                    "expected": "KIT42",
                                    "observationURL": f"http://127.0.0.1:{OBSERVE_PORT}/text",
                                },
                            }
                        )
                    )
                    async with asyncio.timeout(75):
                        await run(profile)
                finally:
                    if process.returncode is None:
                        process.terminate()
                        try:
                            await asyncio.wait_for(process.wait(), timeout=8)
                        except TimeoutError:
                            process.kill()
                            await process.wait()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--credentials-directory", required=True, type=Path)
    parser.add_argument("--cache", default=Path("artifacts/openbmc"), type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        asyncio.run(
            qualify(
                args.cache.resolve(),
                args.credentials_directory.resolve(),
                os.environ.get("QEMU_SYSTEM_ARM", "qemu-system-arm"),
            )
        )
    except Exception as error:  # noqa: BLE001
        parser.exit(1, f"OpenBMC reference check failed ({type(error).__name__})\n")
    print(json.dumps({"check": "openbmc-bletchley-1802", "outcome": "passed"}))


if __name__ == "__main__":
    main()
