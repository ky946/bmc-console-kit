# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import ssl
import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from kubernetes.client.exceptions import ApiException

from bmc_console_kit import cli
from bmc_console_kit.client import ConsoleAPIError, ConsoleClient
from bmc_console_kit.core.kube import claim_name, runtime_name
from bmc_console_kit.recovery import RecoveryError, diagnose, recover
from bmc_console_kit.runtime.main import main as runtime_main
from tests.load import runtime

NAME = "ck-" + "a" * 48
ORIGIN = "https://console.example.test"


def test_sdk_rejects_transport_without_verification():
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.check_hostname = False
    tls.verify_mode = ssl.CERT_NONE
    with pytest.raises(ValueError, match="requires verified HTTPS"):
        ConsoleClient(ORIGIN, "fixture-user", tls=tls)


def test_runtime_emits_allowlisted_startup_termination_before_listening(
    monkeypatch,
    tmp_path,
):
    config = tmp_path / "settings.json"
    config.write_text("{}")
    termination = tmp_path / "termination"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "consolekit-runtime",
            "--config",
            str(config),
            "--credentials",
            str(tmp_path),
            "--termination-log",
            str(termination),
        ],
    )
    with pytest.raises(SystemExit) as result:
        runtime_main()
    assert result.value.code == 2
    assert termination.read_text() == "startup-failed:RuntimeConfigurationInvalid"


def test_sdk_and_cli_keep_existing_inventory_contract(monkeypatch, tmp_path, capsys):
    requests = []
    real_client = httpx.Client

    def handle(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer fixture-user"
        return httpx.Response(202, json={"name": NAME, "phase": "Ready"})

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    identity = tmp_path / "identity"
    identity.write_text("fixture-user\n")
    cli.main(
        [
            "open",
            "fixture",
            "--origin",
            ORIGIN,
            "--identity-file",
            str(identity),
            "--idempotency-key",
            "request-one",
            "--access",
            "ReadWrite",
            "--duration",
            "120",
        ]
    )
    assert json.loads(capsys.readouterr().out)["name"] == NAME
    assert requests[0].headers["Idempotency-Key"] == "request-one"
    assert json.loads(requests[0].content) == {
        "target": "fixture",
        "accessMode": "ReadWrite",
        "durationSeconds": 120,
    }

    for command in (["status"], ["wait", "Ready"], ["ticket"], ["close"]):
        action, *extra = command
        cli.main([action, NAME, *extra, "--origin", ORIGIN, "--identity-file", str(identity)])
        assert json.loads(capsys.readouterr().out)["name"] == NAME
    assert [(r.method, r.url.path) for r in requests] == [
        ("POST", "/v1/sessions"),
        ("GET", f"/v1/sessions/{NAME}"),
        ("GET", f"/v1/sessions/{NAME}"),
        ("POST", f"/v1/sessions/{NAME}/ticket"),
        ("DELETE", f"/v1/sessions/{NAME}"),
    ]


@pytest.mark.parametrize("failure", ["malformed", "array", "transport"])
def test_sdk_unavailable_hides_transport_and_payload_details(monkeypatch, failure):
    def respond(request):
        if failure == "transport":
            raise httpx.ConnectError("private routing detail", request=request)
        if failure == "array":
            return httpx.Response(200, json=["private response"])
        return httpx.Response(200, text="private malformed response")

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw)
    )
    with ConsoleClient(ORIGIN, "fixture-user") as client:
        with pytest.raises(ConsoleAPIError, match="^Console API unavailable$") as error:
            client.status(NAME)
        assert error.value.status is None


def test_wait_bounds_requests_and_stops_polling_at_deadline(monkeypatch):
    now = 0

    def advance(seconds):
        nonlocal now
        now += seconds

    request = Mock(return_value={"phase": "Closing"})
    monkeypatch.setattr(
        "bmc_console_kit.client.time", SimpleNamespace(monotonic=lambda: now, sleep=advance)
    )
    with ConsoleClient(ORIGIN, "fixture-user") as client:
        monkeypatch.setattr(client, "_request", request)
        with pytest.raises(TimeoutError, match="did not converge"):
            client.wait(NAME, "Closed", timeout=1.25)
        assert [call.kwargs["timeout"] for call in request.call_args_list] == [1.25, 0.25]
        assert now == 1.25
        with pytest.raises(RuntimeError, match="closed before readiness"):
            client.wait(NAME, "Ready")
        assert now == 1.25


def test_sdk_preserves_public_http_status_without_response_details(monkeypatch):
    real_client = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(403, text="private detail"))
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real_client(transport=transport, **kwargs)
    )
    with ConsoleClient(ORIGIN, "fixture-user") as client:
        with pytest.raises(ConsoleAPIError, match=r"^Console API returned HTTP 403$") as error:
            client.status(NAME)
        assert error.value.status == 403


@pytest.mark.parametrize(
    "change",
    [
        {"keyIntervalMs": 1001},
        {"expiresAt": "2000-01-01"},
        {"backend": "missing-fixture"},
        {"transport": "serial-raw"},
        {"historySeconds": 30},
        {"consoleType": "Serial", "backend": "serial-tcp", "transport": "rfb-3.8-none"},
        {"consoleType": "Serial", "backend": "serial-tcp", "transport": "typo"},
        {
            "consoleType": "Serial",
            "backend": "serial-tcp",
            "transport": "serial-raw",
            "historySeconds": 1,
        },
    ],
)
def test_preflight_reports_redacted_config_and_backend_failures(tmp_path, capsys, change):
    settings = {
        "backend": "rfb-fixture",
        "endpoint": {"address": "127.0.0.1", "port": 5900, "path": "/", "server_name": None},
        "accessMode": "ReadOnly",
        "expiresAt": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
        **change,
    }
    config = tmp_path / "settings.json"
    config.write_text(json.dumps(settings))
    with pytest.raises(SystemExit) as result:
        cli.main(["preflight", "--config", str(config), "--credentials", str(tmp_path)])
    assert result.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report == {
        "ok": False,
        "reason": "BackendUnavailable"
        if change.get("backend") == "missing-fixture"
        else "RuntimeConfigurationInvalid",
    }


async def test_read_only_probe_observes_frame_and_cleanup():
    async with runtime("rfb-fixture") as (_, fixture, session):
        assert await asyncio.wait_for(cli.probe(session), 4) == {
            "reason": "FramebufferReceived",
            "ok": True,
            "cleanupConfirmed": True,
        }
        assert fixture.text == ""


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (ssl.SSLCertVerificationError("private certificate detail"), "TLSValidationFailed"),
        (
            httpx.HTTPStatusError(
                "private authentication detail",
                request=httpx.Request("POST", "https://bmc.example.test"),
                response=httpx.Response(401),
            ),
            "BMCAuthenticationFailed",
        ),
    ],
)
async def test_preflight_classifies_backend_errors_without_logging_details(failure, reason, caplog):
    async with runtime("rfb-fixture") as (_, _, session):
        session.backend = Mock(open=AsyncMock(side_effect=failure))
        report = await asyncio.wait_for(cli.probe(session), 4)
        assert report == {"ok": False, "reason": reason, "cleanupConfirmed": True}
        assert reason in caplog.text
        assert "private" not in caplog.text


async def test_preflight_distinguishes_unsupported_frame_from_handshake():
    async with runtime("rfb-fixture") as (_, fixture, session):
        # The framebuffer arrives but its encoding is outside the probe's Raw profile.
        frame = fixture.frame()
        fixture.frame = lambda: frame[:12] + bytes.fromhex("00000001") + frame[16:]
        report = await asyncio.wait_for(cli.probe(session), 4)
        assert report == {
            "ok": False,
            "reason": "FramebufferUnsupported",
            "cleanupConfirmed": True,
        }


@pytest.fixture
def awaiting_cleanup():
    client = Mock()
    client.namespace = "test"
    uid = "session-uid"
    target = {"authorityRef": "inventory", "id": "node"}
    client.get.return_value = {
        "metadata": {"name": NAME, "uid": uid},
        "spec": {"targetRef": target},
        "status": {"sessionUID": uid, "phase": "Closing", "reason": "RuntimeCleanupUnknown"},
    }
    client.core.read_namespaced_config_map.return_value = SimpleNamespace(
        metadata=SimpleNamespace(
            name=claim_name(target), uid="claim-uid", resource_version="17", deletion_timestamp=None
        ),
        data={"holder": uid, "session": NAME, "attempt": runtime_name(uid), "podUID": "old-pod"},
    )
    client.core.read_namespaced_pod.side_effect = ApiException(status=404)
    return client


def test_recovery_dry_run_then_updates_only_uid_fenced_claim(awaiting_cleanup):
    client = awaiting_cleanup
    observed = diagnose(client, NAME)
    assert observed["runtime"] is None
    assert observed["claim"]["holder"] == "session-uid"
    assert "spec" not in observed
    assert recover(client, NAME, "session-uid", "example-recovery")["applied"] is False
    client.core.patch_namespaced_config_map.assert_not_called()

    assert recover(client, NAME, "session-uid", "example-recovery", apply=True)["applied"] is True
    patch = client.core.patch_namespaced_config_map.call_args.args[2]
    assert patch == [
        {"op": "test", "path": "/metadata/uid", "value": "claim-uid"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "17"},
        {"op": "add", "path": "/data/recoveryEvidence", "value": "example-recovery"},
        {"op": "add", "path": "/data/cleanup", "value": "confirmed"},
    ]


def test_cluster_cli_uses_selected_context_and_requires_explicit_apply(
    monkeypatch, awaiting_cleanup, capsys
):
    api = object()
    connect = Mock(side_effect=lambda **kwargs: nullcontext(api))
    sessions = Mock(return_value=awaiting_cleanup)
    monkeypatch.setattr("kubernetes.config.new_client_from_config", connect)
    monkeypatch.setattr("bmc_console_kit.core.kube.Sessions", sessions)
    options = ["--kubeconfig", "fixture.yaml", "--context", "fixture", "--namespace", "test"]
    cli.main(["diagnose", NAME, *options])
    assert json.loads(capsys.readouterr().out)["claim"]["holder"] == "session-uid"
    connect.assert_called_once_with(config_file="fixture.yaml", context="fixture")
    sessions.assert_called_once_with("test", api)
    recovery = ["recover", NAME, "--uid", "session-uid", "--evidence", "example-recovery", *options]
    cli.main(recovery)
    assert json.loads(capsys.readouterr().out)["applied"] is False
    awaiting_cleanup.core.patch_namespaced_config_map.assert_not_called()
    cli.main([*recovery, "--apply"])
    assert json.loads(capsys.readouterr().out)["applied"] is True
    awaiting_cleanup.core.patch_namespaced_config_map.assert_called_once()


@pytest.mark.parametrize("change", ["stale-session", "foreign-claim", "running-pod", "other-pod"])
def test_recovery_denies_uncertain_identity_or_running_runtime(awaiting_cleanup, change):
    client = awaiting_cleanup
    if change == "stale-session":
        client.get.return_value["metadata"]["uid"] = "replacement"
    elif change == "foreign-claim":
        client.core.read_namespaced_config_map.return_value.data["holder"] = "other-uid"
    else:
        client.core.read_namespaced_pod.side_effect = None
        client.core.read_namespaced_pod.return_value = SimpleNamespace(
            metadata=SimpleNamespace(uid="other-uid", owner_references=[]),
            status=SimpleNamespace(phase="Running" if change == "running-pod" else "Failed"),
        )
    with pytest.raises(RecoveryError):
        recover(client, NAME, "session-uid", "example-recovery", apply=True)
    client.core.patch_namespaced_config_map.assert_not_called()
