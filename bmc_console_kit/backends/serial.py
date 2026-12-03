# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Byte transports selected by the site binding. SSH never loads ambient identities."""

import asyncio
from urllib.parse import urlsplit
from uuid import UUID

import asyncssh

from bmc_console_kit.runtime.diagnostics import RuntimeFailure


class Stream:
    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    async def read(self):
        return await self.reader.read(16384)

    async def send(self, data):
        self.writer.write(data)
        await self.writer.drain()

    async def close(self):
        self.writer.close()
        await self.writer.wait_closed()
        return True


class TCP:
    def __init__(self, endpoint, credentials):
        self.endpoint = endpoint

    async def open(self):
        return Stream(*await asyncio.open_connection(self.endpoint.address, self.endpoint.port))


class SSHStream(Stream):
    def __init__(self, client, channel):
        super().__init__(channel.stdout, channel.stdin)
        self.client = client

    async def close(self):
        self.client.close()
        await self.client.wait_closed()
        return True


class SSH:
    def __init__(self, endpoint, credentials):
        self.endpoint = endpoint
        self.user = credentials["username"]
        self.key = asyncssh.import_private_key(credentials["ssh-key"])
        if not credentials["known_hosts"].strip() or not self.user:
            raise ValueError("SSH requires a pinned peer and login")
        self.trust = asyncssh.import_known_hosts(credentials["known_hosts"])

    async def open(self):
        try:
            client = await asyncssh.connect(
                self.endpoint.address,
                self.endpoint.port,
                host_key_alias=self.endpoint.server_name or self.endpoint.address,
                known_hosts=self.trust,
                username=self.user,
                client_keys=[self.key],
                preferred_auth="publickey",
                agent_path=None,
                config=None,
                connect_timeout=5,
                login_timeout=6,
                encoding=None,
            )
        except asyncssh.HostKeyNotVerifiable:
            raise RuntimeFailure("SSHPeerUntrusted") from None
        except asyncssh.PermissionDenied:
            raise RuntimeFailure("SSHAuthenticationFailed") from None
        try:
            channel = await client.create_process(request_pty=False, stderr=asyncssh.DEVNULL)
            return SSHStream(client, channel)
        except BaseException:
            client.close()
            await client.wait_closed()
            raise


class NICoSSH(SSH):
    def __init__(self, endpoint, credentials):
        super().__init__(endpoint, credentials)
        if str(UUID(self.user)) != self.user or endpoint.path != "/" + self.user:
            raise ValueError("expected the bound NICo tenant instance")


def nico_login(instance, expected_instance, expected_tenant, endpoint):
    """Resolve the tenant REST response. Routing and port come from the site binding."""
    uri = urlsplit(instance.get("serialConsoleUrl") or "")
    if (
        instance.get("id") != expected_instance
        or instance.get("tenantId") != expected_tenant
        or str(UUID(expected_instance)) != expected_instance
        or not expected_tenant
        or uri.scheme != "ssh"
        or uri.username != expected_instance
        or uri.password is not None
        or uri.hostname != (endpoint.get("server_name") or endpoint["address"])
        or uri.port not in (None, endpoint["port"])
        or uri.path
        or uri.query
        or uri.fragment
        or endpoint["path"] != "/" + expected_instance
    ):
        raise ValueError("NICo tenant, allocation or site mismatch")
    return expected_instance
