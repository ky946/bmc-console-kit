# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import ssl
from urllib.parse import urlsplit

import pytest
from aiohttp import WSMsgType, web
from websockets.exceptions import InvalidStatus

from bmc_console_kit.backends.websocket import OpenBMC
from bmc_console_kit.core.backend import Endpoint
from tests.test_gateway_mtls import certificates, serve  # noqa: F401


@pytest.mark.parametrize("redirect", [False, True])
async def test_openbmc_serial_binary_io_and_logout(certificates, redirect):  # noqa: F811
    events = []
    token = "fixture-session"
    session_path = "/redfish/v1/SessionService/Sessions/fixture"

    async def login(request):
        events.append("login")
        assert await request.json() == {"UserName": "fixture", "Password": "fixture"}
        return web.Response(status=201, headers={"X-Auth-Token": token, "Location": session_path})

    async def uart(request):
        assert request.headers["X-Auth-Token"] == token
        events.append("upgrade")
        if redirect:
            raise web.HTTPTemporaryRedirect("/retired-console")
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        message = await ws.receive()
        assert message.type == WSMsgType.BINARY
        await ws.send_bytes(message.data)
        await ws.close()
        return ws

    async def logout(request):
        assert request.headers["X-Auth-Token"] == token
        events.append("logout")
        return web.Response(status=204)

    async def retired(request):
        events.append("redirected")
        return web.Response(status=410)

    bmc = web.Application()
    bmc.router.add_post("/redfish/v1/SessionService/Sessions", login)
    bmc.router.add_get("/console0", uart)
    bmc.router.add_delete(session_path, logout)
    bmc.router.add_get("/retired-console", retired)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificates / "tls.crt", certificates / "tls.key")
    async with serve(bmc, tls) as origin:
        backend = OpenBMC(
            Endpoint("127.0.0.1", urlsplit(origin).port, "/console0", None),
            {
                "ca.crt": (certificates / "old.crt").read_text(),
                "username": "fixture",
                "password": "fixture",
            },
        )
        if redirect:
            with pytest.raises(InvalidStatus, match="307"):
                await backend.open()
        else:
            stream = await backend.open()
            try:
                await stream.send(b"BOOT\x00\xff\r\x03")
                assert await stream.read() == b"BOOT\x00\xff\r\x03"
                assert await stream.read() == b""
            finally:
                assert await stream.close()
        assert events == ["login", "upgrade", "logout"]
