"""Verify a live firmware emulator via the installed ConsoleKit backend."""

import argparse
import asyncio
import json
import ssl
import struct
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yaml
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from consolekit.core.kube import read_credentials
from consolekit.runtime.main import Session
from consolekit.runtime.rfb import VERSION


@asynccontextmanager
async def runtime(settings, credentials, access):
    session = Session(
        {
            **settings,
            "accessMode": access,
            "expiresAt": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
        },
        credentials,
    )
    server = await asyncio.start_server(session.handle, "127.0.0.1", 0)

    async def close():
        server.close()
        for task in tuple(session.active):
            task.cancel()
        await asyncio.gather(*tuple(session.active), return_exceptions=True)

    try:
        async with server:
            yield server.sockets[0].getsockname()[1], close
    finally:
        for task in tuple(session.active):
            task.cancel()
        await asyncio.gather(*tuple(session.active), return_exceptions=True)
        if not session.safe_to_attach:
            raise RuntimeError("firmware session close unconfirmed")


@asynccontextmanager
async def viewer(port):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)

    async def write(data):
        writer.write(data)
        await writer.drain()

    try:
        if await reader.readexactly(12) != VERSION:
            raise RuntimeError("unexpected RFB version")
        await write(VERSION)
        if await reader.readexactly(2) != b"\x01\x01":
            raise RuntimeError("unexpected runtime security type")
        await write(b"\x01")
        if await reader.readexactly(4) != bytes(4):
            raise RuntimeError("RFB authentication did not complete")
        await write(b"\x01")
        init = await reader.readexactly(24)
        width, height = struct.unpack_from("!HH", init)
        if not 1 <= width <= 4096 or not 1 <= height <= 2160:
            raise RuntimeError("unsupported framebuffer size")
        name_length = struct.unpack_from("!I", init, 20)[0]
        if name_length > 4096:
            raise RuntimeError("unsupported screen name length")
        await reader.readexactly(name_length)
        await write(struct.pack("!BBHHHH", 3, 0, 0, 0, width, height))
        fb = await reader.readexactly(16)
        mode, _, rectangles, x, y, w, h, encoding = struct.unpack("!BBHHHHHi", fb)
        if (mode, rectangles, x, y, w, h, encoding) != (0, 1, 0, 0, width, height, 0):
            raise RuntimeError("fixture check expects a complete Raw framebuffer")
        if init[4] != 32:
            raise RuntimeError("fixture check expects a 32-bit framebuffer")
        pixels = await reader.readexactly(width * height * 4)
        if not any(pixels):
            raise RuntimeError("fixture framebuffer is blank")
        yield write, pixels, reader
    finally:
        writer.close()
        await writer.wait_closed()


async def deny_unauthed(url, tls):
    failed = False
    try:
        async with connect(url, ssl=tls, proxy=None, open_timeout=5):
            raise RuntimeError("firmware accepted anonymous KVM")
    except InvalidStatus as error:
        failed = error.response.status_code in (401, 403)
    if not failed:
        raise RuntimeError("firmware did not report a definite anonymous KVM denial")


async def type_input(write, value):
    for letter in value:
        for state in (1, 0):
            await write(struct.pack("!BBHI", 4, state, 0, ord(letter)))


async def run(path):
    profile = yaml.safe_load(path.read_text())
    endpoint = urlsplit(profile["endpoint"])
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username:
        raise ValueError("firmware endpoint must be HTTPS")
    credentials = read_credentials(path.parent / profile["credentialsDirectory"])
    credentials["ca.crt"] = (path.parent / profile["caFile"]).read_text()
    tls = ssl.create_default_context(cadata=credentials["ca.crt"])
    backend = profile.get("backend", "openbmc")
    settings = {
        "backend": backend,
        "endpoint": {
            "address": endpoint.hostname,
            "port": endpoint.port or 443,
            "path": endpoint.path or "/kvm/0",
            "server_name": None,
        },
    }
    async with httpx.AsyncClient(verify=tls, timeout=4, trust_env=False) as client:
        reply = await client.get(f"https://{endpoint.netloc}/redfish/v1/")
        if reply.status_code not in (200, 401, 403):
            raise RuntimeError("firmware TLS/service check failed")
    print("PASS trusted TLS")
    await deny_unauthed(f"wss://{endpoint.netloc}{settings['endpoint']['path']}", tls)
    print("PASS anonymous KVM denied")

    check = profile["inputCheck"]
    value = check["value"]
    if not value or not value.isascii() or not value.isprintable() or len(value) > 16:
        raise ValueError("invalid fixture text")
    async with httpx.AsyncClient(timeout=2, trust_env=False) as observer:
        async with runtime(settings, credentials, "ReadWrite") as (port, stop):
            async with viewer(port) as (write, before, _):
                print("PASS authenticated KVM and first framebuffer")
                await type_input(write, value)
                for _ in range(20):
                    state = await observer.get(check["observationURL"])
                    if state.text == check["expected"]:
                        break
                    await asyncio.sleep(0.25)
                else:
                    raise RuntimeError("known input did not reach firmware fixture")
            await asyncio.sleep(0.5)
            async with viewer(port) as (_, after, _):
                if before == after:
                    raise RuntimeError("framebuffer did not reflect input after reconnect")
                state = await observer.get(check["observationURL"])
                if state.text != check["expected"]:
                    raise RuntimeError("reconnect changed the observed fixture text")
            print("PASS known input appears once after reconnect")
        async with runtime(settings, credentials, "ReadOnly") as (port, stop):
            async with viewer(port) as (write, _, _):
                await type_input(write, value)
                await asyncio.sleep(0.25)
                state = await observer.get(check["observationURL"])
                if state.text != check["expected"]:
                    raise RuntimeError("read-only session forwarded input")
            print("PASS read-only input blocked")
        async with (
            runtime(settings, credentials, "ReadOnly") as (port, stop),
            viewer(port) as (_, _, reader),
        ):
            await stop()
            async with asyncio.timeout(3):
                if await reader.read() != b"":
                    raise RuntimeError("unexpected buffered RFB data on close")
        print("PASS stream and firmware session cleanup")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--profile",
        type=Path,
        default=Path("artifacts/romulus/emulator.local.yaml"),
    )
    args = parser.parse_args()
    if not args.profile.is_file():
        parser.error("reference profile not found; see docs/firmware.md")

    async def capped_run():
        async with asyncio.timeout(75):
            await run(args.profile)

    try:
        asyncio.run(capped_run())
    except Exception as error:  # noqa: BLE001
        parser.exit(1, f"firmware check failed ({type(error).__name__})\n")
    print(json.dumps({"check": "firmware-rfb", "outcome": "passed"}))


if __name__ == "__main__":
    main()
