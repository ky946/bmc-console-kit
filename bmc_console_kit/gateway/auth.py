# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Signed, purpose-scoped identity and attach credentials."""

import base64
import binascii
import hashlib
import hmac
import json
import time

IDENTITY_AUDIENCE = "consolekit-browser-v1"
ATTACH_AUDIENCE = "consolekit-attach-v1"


def urlsafe(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def decode(data: str) -> bytes:
    return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)


def issue(key: bytes, payload: dict) -> str:
    message = urlsafe(json.dumps(payload, separators=(",", ":")).encode())
    signature = urlsafe(hmac.digest(key, message.encode(), "sha256"))
    return message + "." + signature


def verify(key: bytes, token: str, audience: str) -> dict:
    if not token or len(token) > 2048:
        raise ValueError("invalid credential")
    try:
        message, signature = token.split(".")
        expected = hmac.digest(key, message.encode("ascii"), "sha256")
        if not hmac.compare_digest(decode(signature), expected):
            raise ValueError("invalid credential")
        claims = json.loads(decode(message))
        if (
            not isinstance(claims, dict)
            or claims.get("aud") != audience
            or type(claims.get("exp")) is not int
            or claims["exp"] <= time.time()
            or not isinstance(claims.get("sub"), str)
            or not 1 <= len(claims["sub"]) <= 128
        ):
            raise ValueError("invalid credential")
        return claims
    except (binascii.Error, UnicodeError, ValueError, TypeError):
        raise ValueError("invalid credential") from None


def owner_id(subject: str) -> str:
    return hashlib.sha256(subject.encode()).hexdigest()
