# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Python client for the ConsoleKit inventory API."""

import re
import ssl
import time
from urllib.parse import urlsplit

import httpx


class ConsoleAPIError(Exception):
    def __init__(self, status: int | None):
        super().__init__(
            f"Console API returned HTTP {status}" if status else "Console API unavailable"
        )
        self.status = status


def https_origin(value: str) -> str:
    origin = urlsplit(value)
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username is not None
        or origin.path
        or origin.query
        or origin.fragment
    ):
        raise ValueError("expected an exact HTTPS origin")
    return value


class ConsoleClient:
    def __init__(self, origin: str, identity: str, *, tls: ssl.SSLContext | None = None):
        if not identity.isascii() or not identity.isprintable() or " " in identity:
            raise ValueError("invalid identity credential")
        if tls is not None and (not tls.check_hostname or tls.verify_mode != ssl.CERT_REQUIRED):
            raise ValueError("the API client requires verified HTTPS")
        self._http = httpx.Client(
            base_url=https_origin(origin),
            headers={"Authorization": "Bearer " + identity},
            verify=tls if tls is not None else True,
            timeout=5,
            trust_env=False,
            follow_redirects=False,
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._http.close()

    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.RequestError:
            raise ConsoleAPIError(None) from None
        if not response.is_success:
            raise ConsoleAPIError(response.status_code)
        try:
            payload = response.json()
        except ValueError:
            raise ConsoleAPIError(None) from None
        if not isinstance(payload, dict):
            raise ConsoleAPIError(None)
        return payload

    @staticmethod
    def _session_path(name: str) -> str:
        if re.fullmatch(r"ck-[0-9a-f]{48}", name) is None:
            raise ValueError("invalid inventory session name")
        return "/v1/sessions/" + name

    def open(
        self,
        target: str,
        idempotency_key: str,
        *,
        access: str = "ReadOnly",
        duration: int | None = None,
        console_type: str = "Graphical",
    ) -> dict:
        payload = {"target": target, "accessMode": access}
        if console_type != "Graphical":
            payload["consoleType"] = console_type
        if duration is not None:
            payload["durationSeconds"] = duration
        return self._request(
            "POST", "/v1/sessions", json=payload, headers={"Idempotency-Key": idempotency_key}
        )

    def status(self, name: str) -> dict:
        return self._request("GET", self._session_path(name))

    def ticket(self, name: str) -> dict:
        return self._request("POST", self._session_path(name) + "/ticket")

    def request_close(self, name: str) -> dict:
        return self._request("DELETE", self._session_path(name))

    def wait(self, name: str, phase: str, *, timeout: float = 30) -> dict:
        if phase not in ("Ready", "Closed") or not 0 < timeout <= 300:
            raise ValueError("invalid wait phase or timeout")
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("session phase did not converge")
            status = self._request("GET", self._session_path(name), timeout=min(5, remaining))
            if status.get("phase") == phase:
                return status
            if phase == "Ready" and status.get("phase") in ("Closing", "Closed"):
                raise RuntimeError("the session closed before readiness")
            time.sleep(max(0, min(1, deadline - time.monotonic())))
