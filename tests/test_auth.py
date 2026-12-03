# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import time

import pytest

from bmc_console_kit.core.kube import ready, runtime_name, stable_name
from bmc_console_kit.gateway.auth import ATTACH_AUDIENCE, IDENTITY_AUDIENCE, issue, verify


def test_attach_is_purpose_bound_and_expires():
    now = int(time.time())
    key = b"suite-key" * 8
    claims = {"sub": "operator", "exp": now + 60, "aud": ATTACH_AUDIENCE}
    token = issue(key, claims)
    assert verify(key, token, ATTACH_AUDIENCE) == claims
    with pytest.raises(ValueError):
        verify(key, token, IDENTITY_AUDIENCE)
    with pytest.raises(ValueError):
        verify(b"second-independent-key", token, ATTACH_AUDIENCE)
    with pytest.raises(ValueError):
        verify(key, issue(key, {**claims, "exp": now - 1}), ATTACH_AUDIENCE)


def test_session_uid_and_generation_fence():
    obj = {
        "metadata": {"uid": "session-one", "generation": 1},
        "spec": {"desiredState": "Open"},
        "status": {"phase": "Ready", "observedGeneration": 1, "sessionUID": "session-one"},
    }
    assert ready(obj)
    obj["metadata"]["generation"] = 2
    assert not ready(obj)
    obj["metadata"]["generation"] = 1
    obj["metadata"]["uid"] = "session-two"
    assert not ready(obj)
    assert runtime_name("session-one") != runtime_name("session-two")
    assert stable_name("inventory", "viewer", "key") != stable_name("inventory", "other", "key")
