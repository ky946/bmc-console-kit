# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import ssl
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from bmc_console_kit.backends import websocket
from bmc_console_kit.core import backend
from bmc_console_kit.core.backend import Endpoint, UncertainOpen

CREDENTIALS = {"username": "fixture-user", "password": "fixture-password"}


async def test_ami_uses_tls_verification_and_approved_server_name(monkeypatch):
    socket = Mock()
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr(websocket, "DirectConnect", connect)
    transport = websocket.AMI(Endpoint("192.0.2.10", 443, "/kvm", "bmc.example.test"), CREDENTIALS)

    connection = await transport.open()

    assert connection.socket is socket
    connect.assert_awaited_once()
    assert connect.call_args.args == ("wss://192.0.2.10:443/kvm",)
    options = connect.call_args.kwargs
    assert options["server_hostname"] == "bmc.example.test"
    assert options["ssl"].check_hostname
    assert options["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert options["additional_headers"]["Authorization"].startswith("Basic ")
    assert options["proxy"] is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ssl.SSLCertVerificationError(), ssl.SSLCertVerificationError),
        (ConnectionRefusedError(), ConnectionRefusedError),
        (TimeoutError(), UncertainOpen),
    ],
)
async def test_ami_distinguishes_rejected_and_unconfirmed_open(monkeypatch, error, expected):
    monkeypatch.setattr(websocket, "DirectConnect", AsyncMock(side_effect=error))
    transport = websocket.AMI(Endpoint("192.0.2.10", 443, "/kvm", None), CREDENTIALS)

    with pytest.raises(expected):
        await transport.open()


@pytest.mark.parametrize(
    ("close_code", "logout_status", "confirmed"),
    [(1000, 204, True), (1001, 404, True), (1000, 503, False), (1006, 204, False)],
)
async def test_openbmc_cleanup_requires_websocket_close_and_redfish_logout(
    monkeypatch, close_code, logout_status, confirmed
):
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(
                201,
                headers={
                    "X-Auth-Token": "fixture-token",
                    "Location": "/redfish/v1/SessionService/Sessions/fixture",
                },
            )
        return httpx.Response(logout_status)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(websocket.httpx, "AsyncClient", Mock(return_value=http_client))
    socket = Mock(close=AsyncMock(), close_code=close_code)
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr(websocket, "DirectConnect", connect)
    transport = websocket.OpenBMC(Endpoint("192.0.2.10", 443, "/kvm", None), CREDENTIALS)

    connection = await transport.open()
    assert await connection.close() is confirmed

    assert [(r.method, r.url.path) for r in requests] == [
        ("POST", "/redfish/v1/SessionService/Sessions"),
        ("DELETE", "/redfish/v1/SessionService/Sessions/fixture"),
    ]
    assert requests[1].headers["X-Auth-Token"] == "fixture-token"
    assert connect.call_args.kwargs["additional_headers"] == {"X-Auth-Token": "fixture-token"}
    socket.close.assert_awaited_once()
    assert http_client.is_closed


@pytest.mark.parametrize("matches", [0, 2])
def test_plugin_selection_requires_one_implementation(monkeypatch, matches):
    plugins = [Mock() for _ in range(matches)]
    entry_points = Mock(return_value=plugins)
    monkeypatch.setattr(backend, "entry_points", entry_points)

    with pytest.raises(ValueError, match="missing or ambiguous transport plugin"):
        backend.backend_factory("fixture")

    entry_points.assert_called_once_with(group="consolekit.backends.v1", name="fixture")
    for plugin in plugins:
        plugin.load.assert_not_called()
