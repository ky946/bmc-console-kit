# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""TLS-only BMC WebSocket transports."""

import base64
import re
import ssl
from contextlib import suppress
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosedOK, InvalidStatus

from bmc_console_kit.core.backend import Endpoint, UncertainOpen
from bmc_console_kit.core.websocket import DirectConnect


class RFBWebSocket:
    def __init__(self, socket: ClientConnection, logout=None):
        self.socket = socket
        self.logout = logout

    async def read(self) -> bytes:
        try:
            payload = await self.socket.recv()
        except ConnectionClosedOK:
            return b""
        if isinstance(payload, str):
            raise TypeError("expected binary KVM data")
        return payload

    async def send(self, data: bytes) -> None:
        await self.socket.send(data)

    async def close(self) -> bool:
        closed = False
        try:
            await self.socket.close()
            closed = self.socket.close_code in (1000, 1001)
        finally:
            if self.logout is not None:
                closed = await self.logout() and closed
        return closed


class AMI:
    def __init__(self, endpoint: Endpoint, credentials: dict[str, str]):
        if not credentials.get("username") or not credentials.get("password"):
            raise ValueError("missing BMC credentials")
        address = endpoint.address
        if ":" in address:
            address = f"[{address}]"
        self.origin = f"https://{address}:{endpoint.port}"
        self.kvm_uri = f"wss://{address}:{endpoint.port}{endpoint.path}"
        self.tls = ssl.create_default_context(cadata=credentials.get("ca.crt"))
        self.endpoint = endpoint
        self.credentials = credentials

    async def _upgrade(self, headers: dict[str, str]) -> ClientConnection:
        return await DirectConnect(
            self.kvm_uri,
            ssl=self.tls,
            server_hostname=self.endpoint.server_name or self.endpoint.address,
            origin=self.origin,
            additional_headers=headers,
            compression=None,
            proxy=None,
            open_timeout=6,
            close_timeout=2,
            max_size=8 * 1024 * 1024,
            max_queue=4,
        )

    async def open(self) -> RFBWebSocket:
        user, password = self.credentials["username"], self.credentials["password"]
        encoded = base64.b64encode(f"{user}:{password}".encode()).decode()
        try:
            return RFBWebSocket(await self._upgrade({"Authorization": "Basic " + encoded}))
        except (InvalidStatus, ssl.SSLError, ConnectionRefusedError):
            raise
        except Exception as error:
            raise UncertainOpen from error


class OpenBMC(AMI):
    """Redfish session authentication and KVM stream for the reference firmware test."""

    async def open(self) -> RFBWebSocket:
        if self.endpoint.server_name not in (None, self.endpoint.address):
            raise ValueError("OpenBMC test certificates must cover the approved address")
        client = httpx.AsyncClient(verify=self.tls, timeout=5, trust_env=False)
        token = None
        path = None

        async def logout() -> bool:
            try:
                result = await client.delete(path, headers={"X-Auth-Token": token})
                return result.status_code in (200, 204, 404)
            finally:
                await client.aclose()

        try:
            response = await client.post(
                self.origin + "/redfish/v1/SessionService/Sessions",
                json={
                    "UserName": self.credentials["username"],
                    "Password": self.credentials["password"],
                },
            )
            response.raise_for_status()
            token = response.headers["X-Auth-Token"]
            location = urlsplit(response.headers["Location"])
            if (
                (location.netloc and f"{location.scheme}://{location.netloc}" != self.origin)
                or location.query
                or location.fragment
                or not re.fullmatch(
                    r"/redfish/v1/SessionService/Sessions/[A-Za-z0-9_-]+", location.path
                )
            ):
                raise ValueError("invalid BMC session reference")
            path = self.origin + location.path
            socket = await self._upgrade({"X-Auth-Token": token})
            return RFBWebSocket(socket, logout)
        except BaseException as error:
            cleaned = False
            if token and path:
                with suppress(Exception):
                    cleaned = await logout()
            else:
                await client.aclose()
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (
                400,
                401,
                403,
            ):
                raise
            if not cleaned or not isinstance(error, InvalidStatus):
                raise UncertainOpen from error
            raise
