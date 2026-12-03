# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Optional mutual TLS for the site gateway to ConsoleKit link."""

import re
import ssl
from pathlib import Path

from aiohttp import web

DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def configure(directory: Path, peer_names: list[str]):
    if not isinstance(peer_names, list) or not peer_names:
        raise ValueError("mTLS requires an allowed peer DNS name")
    if any(
        not isinstance(name, str)
        or len(name) > 253
        or not all(DNS_LABEL.fullmatch(label) for label in name.lower().split("."))
        for name in peer_names
    ):
        raise ValueError("mTLS peer names must be exact DNS names")
    peers = {name.lower() for name in peer_names}

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.verify_mode = ssl.CERT_REQUIRED
    tls.load_cert_chain(directory / "tls.crt", directory / "tls.key")
    tls.load_verify_locations(cafile=directory / "ca.crt")

    @web.middleware
    async def require_peer(request, handler):
        transport = request.transport
        certificate = transport.get_extra_info("peercert") if transport else None
        if not certificate or not any(
            kind == "DNS" and name.lower() in peers
            for kind, name in certificate.get("subjectAltName", ())
        ):
            raise web.HTTPForbidden()
        return await handler(request)

    return tls, require_peer
