# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Stable, redacted diagnostics for the runtime and operator tools."""

import ssl

import httpx
from websockets.exceptions import InvalidStatus

from bmc_console_kit.core.backend import UncertainOpen


class RuntimeFailure(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def backend_failure(error: Exception) -> str:
    """Classify an error by type without including URLs, payloads or credentials."""
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, RuntimeFailure):
            return current.reason
        if isinstance(current, ssl.SSLError):
            return "TLSValidationFailed"
        if isinstance(current, httpx.ReadTimeout):
            return "BMCResponseTimeout"
        if isinstance(current, (httpx.HTTPStatusError, InvalidStatus)):
            if current.response.status_code in (401, 403):
                return "BMCAuthenticationFailed"
            return "KVMHandshakeFailed"
        if isinstance(current, ConnectionRefusedError):
            return "BMCUnreachable"
        current = current.__cause__
    if isinstance(error, UncertainOpen):
        return "UpstreamOpenUncertain"
    if isinstance(error, (OSError, httpx.TransportError)):
        return "BMCUnreachable"
    return "BackendOpenFailed"
