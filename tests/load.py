# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Bounded ConsoleKit load checks using only disposable loopback fixtures."""

import argparse
import asyncio
import json
import struct
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientSession, WSMsgType, WSServerHandshakeError, web

from bmc_console_kit.core.kube import runtime_name, session_document, stable_name
from bmc_console_kit.gateway import app
from bmc_console_kit.gateway.auth import ATTACH_AUDIENCE, IDENTITY_AUDIENCE, issue, owner_id
from bmc_console_kit.runtime.main import Session
from tests.firmware.run import type_input, viewer
from tests.fixtures.rfb_server import HEIGHT, WIDTH, Fixture

STREAMS = 16
FRAMES_PER_STREAM = 1000
RECONNECTS_PER_STREAM = 4
GATEWAY_HOLD_SECONDS = 6
FRAME_REQUEST = struct.pack("!BBHHHH", 3, 0, 0, 0, WIDTH, HEIGHT)


def graphical_fixture(gateway, name, uid, mode):
    binding = {
        "sourceRef": {"kind": "inventory", "deploymentID": "site", "resourceID": name},
        "targetRef": {"authorityRef": "site", "id": name},
        "entryPointRef": gateway.entry,
        "backend": "rfb-fixture",
        "profileRef": "fixture",
    }
    gateway.targets[name] = {"binding": binding, "subjects": ["fixture"], "accessModes": [mode]}
    doc = session_document(
        name,
        binding,
        mode,
        30,
        {
            "consolekit.io/owner": owner_id("fixture"),
            "consolekit.io/inventory-target": name,
        },
    )
    doc["metadata"].update(uid=uid, generation=1)
    return doc


@asynccontextmanager
async def loopback_server(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


@asynccontextmanager
async def runtime(backend, *, read_only=False, interval=0):
    fixture = Fixture()
    async with loopback_server(fixture.handle) as upstream:
        session = Session(
            {
                "backend": backend,
                "endpoint": {
                    "address": "127.0.0.1",
                    "port": upstream,
                    "path": "/",
                    "server_name": None,
                },
                "accessMode": "ReadOnly" if read_only else "ReadWrite",
                "expiresAt": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
                "keyIntervalMs": interval,
            },
            {},
        )
        async with await session.listen("127.0.0.1", 0) as server:
            try:
                yield server.sockets[0].getsockname()[1], fixture, session
            finally:
                await session.stop_connections()
                assert session.safe_to_attach


async def exercise_stream(backend, read_only):
    async with runtime(backend, read_only=read_only) as (port, fixture, session):
        async with viewer(port) as (write, _, reader):
            rival, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                assert await rival.read(1) == b"", "second viewer should be rejected"
            finally:
                writer.close()
                await writer.wait_closed()
            expected_frame = fixture.frame()
            for _ in range(FRAMES_PER_STREAM):
                await write(FRAME_REQUEST)
                assert await reader.readexactly(len(expected_frame)) == expected_frame
            await type_input(write, "KIT42")
            if not read_only:
                async with fixture.changed:
                    await fixture.changed.wait_for(lambda: fixture.text == "KIT42")
            # Ordered frame request confirms the runtime has processed the input.
            await write(FRAME_REQUEST)
            expected_frame = fixture.frame()
            assert await reader.readexactly(len(expected_frame)) == expected_frame
            assert fixture.text == ("" if read_only else "KIT42")
        for _ in range(RECONNECTS_PER_STREAM):
            await session.idle.wait()
            async with viewer(port) as (_, pixels, _):
                assert pixels == expected_frame[16:]
        await session.idle.wait()


async def pacing(backend, interval):
    async with runtime(backend, interval=interval) as (port, fixture, session):
        async with viewer(port) as (write, _, _):
            started = time.monotonic()
            await type_input(write, "KIT42")
            async with fixture.changed:
                await fixture.changed.wait_for(lambda: fixture.text == "KIT42")
            elapsed = time.monotonic() - started
            assert elapsed >= 4 * interval / 1000 - 0.01
        await session.idle.wait()
        return round(elapsed * 1000)


def inventory_load():
    config = {
        "origin": "https://console.example.test",
        "namespace": "load",
        "entryPointRef": "inventory",
    }
    gateway = app.Gateway(config, b"i" * 32, b"t" * 32, {})
    targets = {f"node-{i}": {"subjects": ["viewer"], "grantRevision": str(i)} for i in range(1024)}
    with TemporaryDirectory() as directory:
        path = gateway.settings_path = Path(directory) / "gateway.json"
        path.write_text(json.dumps({"targets": targets}))
        start = time.process_time_ns()
        for i in range(512):
            assert gateway.inventory()[f"node-{i}"]["grantRevision"] == str(i)
        elapsed = time.process_time_ns() - start
        replacement = path.with_suffix(".next")
        replacement.write_text('{"targets":{}}')
        replacement.replace(path)
        assert gateway.inventory() == {}
        return round(elapsed / 1e6, 3)


async def exercise_gateway():
    cookie_key, ticket_key = b"i" * 32, b"t" * 32
    origin = "https://console.example.test"
    expires = int(time.time()) + 30
    identity = issue(cookie_key, {"aud": IDENTITY_AUDIENCE, "sub": "fixture", "exp": expires})
    sessions = {}
    tickets = []
    payload = b"fixture-watch"

    async def echo(reader, writer):
        try:
            while data := await reader.read(4096):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    gateway = app.Gateway(
        {"origin": origin, "namespace": "load", "entryPointRef": "inventory"},
        cookie_key,
        ticket_key,
        sessions,
    )
    assert gateway.max_sockets == STREAMS
    for index in range(STREAMS + 4):
        name = stable_name("loopback", str(index))
        uid = f"load-{index}"
        sessions[name] = {
            **graphical_fixture(gateway, name, uid, "ReadOnly"),
            "status": {
                "phase": "Ready",
                "observedGeneration": 1,
                "sessionUID": uid,
                "expiresAt": datetime.fromtimestamp(expires, UTC).isoformat(),
                "endpoint": {"host": f"{runtime_name(uid)}.load.svc", "port": 5900},
            },
        }
        tickets.append(
            issue(
                ticket_key,
                {
                    "aud": ATTACH_AUDIENCE,
                    "sub": "fixture",
                    "exp": expires,
                    "name": name,
                    "uid": uid,
                    "entry": "inventory",
                    "mode": "ReadOnly",
                },
            )
        )

    async with loopback_server(echo) as port:

        async def dial(host, service_port):
            assert host.endswith(".load.svc") and service_port == 5900
            return await asyncio.open_connection("127.0.0.1", port)

        # Keep the production authorization and socket code. Substitute only cluster DNS.
        local_sockets = SimpleNamespace(**{**vars(asyncio), "open_connection": dial})
        server = web.Application()
        server.router.add_get("/websockify", gateway.websocket)
        runner = web.AppRunner(server, access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            viewer_port = runner.addresses[0][1]
            headers = {"Origin": origin, "Cookie": f"{app.COOKIE}={identity}"}
            url = f"http://127.0.0.1:{viewer_port}/websockify"
            async with ClientSession(headers=headers) as client:

                def attach(ticket):
                    return client.ws_connect(url, params={"ticket": ticket}, protocols=("binary",))

                async def echo_check(socket):
                    await socket.send_bytes(payload)
                    reply = await socket.receive()
                    assert reply.type == WSMsgType.BINARY and reply.data == payload

                async def expect_capacity_rejection(ticket):
                    try:
                        async with attach(ticket):
                            raise AssertionError("socket accepted beyond the gateway cap")
                    except WSServerHandshakeError as error:
                        assert error.status == 503

                with patch.object(app, "asyncio", local_sockets):
                    sockets = await asyncio.gather(
                        *(attach(ticket) for ticket in tickets[:STREAMS])
                    )
                    try:
                        assert gateway.active_sockets == STREAMS
                        await asyncio.gather(*(echo_check(socket) for socket in sockets))
                        await asyncio.gather(
                            *(expect_capacity_rejection(ticket) for ticket in tickets[STREAMS:])
                        )
                        for _ in range(GATEWAY_HOLD_SECONDS):
                            await asyncio.sleep(1)
                            await asyncio.gather(*(echo_check(socket) for socket in sockets))
                        await sockets[0].close()
                        while gateway.active_sockets == STREAMS:
                            await asyncio.sleep(0.01)
                        async with attach(tickets[STREAMS]) as replacement:
                            await echo_check(replacement)
                    finally:
                        await asyncio.gather(*(socket.close() for socket in sockets))
                    while gateway.active_sockets:
                        await asyncio.sleep(0.01)
        finally:
            await runner.cleanup()


async def run(backend, runtime_only):
    async with asyncio.timeout(45):
        started = time.monotonic()
        await asyncio.gather(
            *(exercise_stream(backend, index % 2 == 0) for index in range(STREAMS))
        )
        result = {
            "backend": backend,
            "parallel_rfb_streams": STREAMS,
            "verified_frames_in_burst": STREAMS * FRAMES_PER_STREAM,
            "raw_pixel_bytes_in_burst": STREAMS * FRAMES_PER_STREAM * WIDTH * HEIGHT * 4,
            "reconnects": STREAMS * RECONNECTS_PER_STREAM,
            "rfb_scenario_seconds": round(time.monotonic() - started, 3),
        }
        intervals = (0, 250, 750, 1000)
        result["five_key_burst_milliseconds"] = dict(
            zip(
                intervals,
                await asyncio.gather(*(pacing(backend, ms) for ms in intervals)),
                strict=True,
            )
        )
        if not runtime_only:
            await exercise_gateway()
            result.update(
                inventory_512_checks_cpu_ms=inventory_load(),
                gateway_active_sockets=STREAMS,
                gateway_capacity_rejections=4,
                gateway_hold_seconds=GATEWAY_HOLD_SECONDS,
                gateway_recovered_slot=True,
            )
        print(json.dumps(result, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--backend", default="rfb-fixture", help="installed plain TCP fixture backend"
    )
    parser.add_argument("--runtime-only", action="store_true", help="skip the shared gateway check")
    args = parser.parse_args()
    asyncio.run(run(args.backend, args.runtime_only))


if __name__ == "__main__":
    main()
