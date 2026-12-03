# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from kubernetes.client.exceptions import ApiException

from bmc_console_kit.core.kube import Sessions, runtime_name, session_document, stable_name
from bmc_console_kit.gateway import app, auth

NOW = 1_800_000_000


def test_projected_inventory_reads_each_revision_and_refuses_unavailable_data(
    gateway, tmp_path, monkeypatch
):
    path = tmp_path / "gateway.json"
    gateway.settings_path = path
    path.symlink_to("..data/gateway.json")
    for revision, mode in (("v1", "a"), ("v2", "b")):
        directory = tmp_path / revision
        directory.mkdir()
        data = directory / "gateway.json"
        data.write_text(json.dumps({"targets": {"uart": mode}}))
        os.utime(data, ns=(10**18, 10**18))
    current = tmp_path / "..data"
    current.symlink_to("v1")
    parse = Mock(wraps=json.loads)
    monkeypatch.setattr(json, "loads", parse)
    assert gateway.inventory() == gateway.inventory() == {"uart": "a"}
    assert parse.call_count == 1
    next_link = tmp_path / "..data-new"
    next_link.symlink_to("v2")
    next_link.replace(current)
    assert gateway.inventory() == {"uart": "b"}
    assert parse.call_count == 2
    path.write_text("{")
    with pytest.raises(RuntimeError, match="InventoryUnavailable"):
        gateway.inventory()
    path.write_text('{"targets": []}')
    with pytest.raises(RuntimeError, match="InventoryUnavailable"):
        gateway.inventory()
    path.write_text('{"targets": {}}')
    assert gateway.inventory() == {}
    path.unlink()
    with pytest.raises(FileNotFoundError):
        gateway.inventory()


def test_inventory_rejects_edit_during_read(gateway, tmp_path, monkeypatch):
    path = gateway.settings_path = tmp_path / "gateway.json"
    path.write_text('{"targets":{"old":1}}')
    load = json.load

    def changed(stream):
        settings = load(stream)
        path.write_text('{"targets":{}}')
        return settings

    monkeypatch.setattr(json, "load", changed)
    with pytest.raises(RuntimeError, match="InventoryUnavailable"):
        gateway.inventory()
    monkeypatch.setattr(json, "load", load)
    assert gateway.inventory() == {}


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    clock = SimpleNamespace(time=lambda: NOW)
    monkeypatch.setattr(app, "time", clock)
    monkeypatch.setattr(auth, "time", clock)
    (tmp_path / "username").write_text("fixture-user")
    (tmp_path / "password").write_text("fixture-password")
    binding = {
        "sourceRef": {"kind": "inventory", "deploymentID": "site", "resourceID": "node"},
        "targetRef": {"authorityRef": "site", "id": "node"},
        "entryPointRef": "inventory",
        "backend": "openbmc",
        "profileRef": "openbmc-v1",
        "maxDurationSeconds": 120,
    }
    return app.Gateway(
        {
            "origin": "https://console.example.test",
            "namespace": "test",
            "entryPointRef": "inventory",
            "targets": {
                "node": {
                    "binding": binding,
                    "subjects": ["operator"],
                    "accessModes": ["ReadOnly"],
                    "credentialsDirectory": str(tmp_path),
                }
            },
        },
        b"i" * 32,
        b"t" * 32,
        Mock(spec_set=Sessions),
    )


@pytest.fixture
def session(gateway):
    session = session_document(
        stable_name("inventory", "operator", "request-one"),
        gateway.targets["node"]["binding"],
        "ReadOnly",
        60,
        {
            "consolekit.io/owner": auth.owner_id("operator"),
            "consolekit.io/inventory-target": "node",
        },
    )
    session["metadata"].update(uid="session-uid", generation=1)
    session["status"] = {
        "phase": "Ready",
        "observedGeneration": 1,
        "sessionUID": "session-uid",
        "expiresAt": datetime.fromtimestamp(NOW + 60, UTC).isoformat(),
        "endpoint": {"host": f"{runtime_name('session-uid')}.test.svc", "port": 5900},
    }
    return session


def browser_request(gateway, session, *, subject="operator", lifetime=25):
    identity = auth.issue(
        gateway.identity_key,
        {"aud": auth.IDENTITY_AUDIENCE, "sub": subject, "exp": NOW + lifetime},
    )
    return SimpleNamespace(
        headers={"Origin": gateway.origin, "Idempotency-Key": "request-one"},
        cookies={app.COOKIE: identity},
        method="POST",
        match_info={"name": session["metadata"]["name"]},
    )


async def test_create_reuses_request_identity_and_installs_owned_credentials(gateway, session):
    request = browser_request(gateway, session)
    request.json = AsyncMock(return_value={"target": "node", "durationSeconds": 60})
    gateway.sessions.create.return_value = session

    response = await gateway.create(request)

    assert response.status == 202
    assert json.loads(response.text)["uid"] == "session-uid"
    document = gateway.sessions.create.call_args.args[0]
    assert document["metadata"]["name"] == session["metadata"]["name"]
    assert document["metadata"]["annotations"] == session["metadata"]["annotations"]
    assert document["spec"] == session["spec"]
    gateway.sessions.install_secret.assert_called_once_with(
        session, {"username": "fixture-user", "password": "fixture-password"}
    )


async def test_create_retry_skips_cleanup_confirmed_session(gateway, session):
    request = browser_request(gateway, session)
    request.json = AsyncMock(return_value={"target": "node", "durationSeconds": 60})
    session["status"]["phase"] = "Closed"
    gateway.sessions.create.return_value = session

    response = await gateway.create(request)

    assert response.status == 202
    assert json.loads(response.text)["phase"] == "Closed"
    gateway.sessions.install_secret.assert_not_called()


async def test_gateway_rejects_writes_to_read_only_target(gateway, session):
    request = browser_request(gateway, session)
    request.json = AsyncMock(return_value={"target": "node", "accessMode": "ReadWrite"})

    with pytest.raises(web.HTTPForbidden):
        await gateway.create(request)

    gateway.sessions.create.assert_not_called()


@pytest.mark.parametrize("change", ["removed", "subject", "mode", "binding", "legacy"])
async def test_graphical_ticket_rechecks_bound_inventory(gateway, session, change):
    gateway.sessions.get.return_value = session
    request = browser_request(gateway, session)
    assert (await gateway.ticket(request)).status == 200
    target = gateway.targets["node"]
    gateway.targets["other-alias"] = {**target, "subjects": ["operator"]}
    if change == "removed":
        del gateway.targets["node"]
    elif change == "subject":
        target["subjects"] = []
    elif change == "mode":
        target["accessModes"] = []
    elif change == "binding":
        target["binding"]["profileRef"] = "replacement"
    else:
        del session["metadata"]["annotations"]["consolekit.io/inventory-target"]
    with pytest.raises(web.HTTPForbidden):
        await gateway.ticket(request)


@pytest.mark.parametrize("mismatch", ["subject", "entry"])
async def test_status_requires_session_owner_and_entry(gateway, session, mismatch):
    request = browser_request(
        gateway, session, subject="another-operator" if mismatch == "subject" else "operator"
    )
    if mismatch == "entry":
        session["spec"]["entryPointRef"] = "another-entry"
    gateway.sessions.get.return_value = session

    with pytest.raises(web.HTTPNotFound):
        await gateway.status(request)


@pytest.mark.parametrize(
    ("identity_lifetime", "session_lifetime", "ticket_lifetime"),
    [(25, 60, 25), (60, 15, 15), (60, 60, 45)],
)
async def test_ticket_expires_at_earliest_deadline(
    gateway, session, identity_lifetime, session_lifetime, ticket_lifetime
):
    session["status"]["expiresAt"] = datetime.fromtimestamp(NOW + session_lifetime, UTC).isoformat()
    gateway.sessions.get.return_value = session
    request = browser_request(gateway, session, lifetime=identity_lifetime)

    response = json.loads((await gateway.ticket(request)).text)

    viewer = urlsplit(response["viewerURL"])
    query = parse_qs(viewer.query)
    assert viewer.path == "/vnc.html"
    assert query["view_only"] == ["1"]
    socket = urlsplit(query["path"][0])
    assert socket.path == "websockify"
    ticket = parse_qs(socket.query)["ticket"][0]
    claims = auth.verify(gateway.ticket_key, ticket, auth.ATTACH_AUDIENCE)
    assert claims["sub"] == "operator"
    assert claims["name"] == session["metadata"]["name"]
    assert claims["entry"] == "inventory"
    assert response["expiresAt"] == claims["exp"] == NOW + ticket_lifetime
    assert gateway.validate_route(session, claims) == session["status"]["endpoint"]["host"]


@pytest.mark.parametrize("change", ["replacement", "closing", "changed-port", "expired"])
def test_attach_route_requires_current_ready_uid_and_endpoint(gateway, session, change):
    claims = {"uid": "session-uid", "mode": "ReadOnly"}
    if change == "replacement":
        session["metadata"]["uid"] = session["status"]["sessionUID"] = "replacement"
    elif change == "closing":
        session["spec"]["desiredState"] = "Closed"
    elif change == "changed-port":
        session["status"]["endpoint"]["port"] = 5901
    else:
        session["status"]["expiresAt"] = datetime.fromtimestamp(NOW, UTC).isoformat()

    with pytest.raises(web.HTTPForbidden):
        gateway.validate_route(session, claims)


async def test_websocket_rejects_different_browser_origin(gateway, session):
    request = browser_request(gateway, session)
    request.headers["Origin"] = "https://other.example.test"

    with pytest.raises(web.HTTPForbidden):
        await gateway.websocket(request)

    gateway.sessions.get.assert_not_called()


@pytest.mark.parametrize(
    ("identity_lifetime", "session_lifetime", "ticket_lifetime"),
    [(0, 60, 30), (60, 0, 30), (60, 60, 0)],
)
async def test_proxy_checks_first_deadline_before_upgrading(
    gateway, monkeypatch, identity_lifetime, session_lifetime, ticket_lifetime
):
    socket = Mock(
        prepared=False,
        can_prepare=Mock(return_value=SimpleNamespace(ok=True)),
        prepare=AsyncMock(),
    )
    writer = Mock()
    reader = asyncio.StreamReader()
    dial = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(app.web, "WebSocketResponse", Mock(return_value=socket))
    monkeypatch.setattr(app.asyncio, "open_connection", dial)
    gateway.attach_route = AsyncMock(return_value=("runtime", NOW + session_lifetime))
    with pytest.raises(web.HTTPForbidden):
        await gateway.proxy(
            Mock(),
            {"sub": "operator", "exp": NOW + identity_lifetime},
            {"exp": NOW + ticket_lifetime},
            "runtime",
            NOW + session_lifetime,
        )
    dial.assert_awaited_once_with("runtime", 5900)
    writer.close.assert_called_once()
    socket.prepare.assert_not_awaited()


async def test_gateway_errors_keep_kubernetes_details_out_of_response():
    handler = AsyncMock(side_effect=ApiException(status=503, reason="test backend detail"))

    response = await app.redacted_errors(Mock(), handler)

    assert response.status == 503
    assert json.loads(response.text) == {"error": "SessionRequestFailed"}
    assert response.headers["Cache-Control"] == "no-store"


async def test_nico_emulated_tenant_binding_delegates_only_instance_identity(
    gateway, session, tmp_path
):
    from tests.test_serial import INSTANCE

    target = gateway.targets["node"]
    (tmp_path / "ssh-key").write_text("fixture-tenant-key")
    (tmp_path / "known_hosts").write_text("verified-fixture-host")
    target.update(
        allocationID=INSTANCE,
        tenantID="tenant-a",
        grantRevision="1",
        grantExpiresAt=NOW + 60,
        instance={
            "id": INSTANCE,
            "tenantId": "tenant-a",
            "serialConsoleUrl": f"ssh://{INSTANCE}@ssh.example",
        },
    )
    target["binding"].update(
        consoleType="Serial",
        backend="nico-ssh",
        endpoint={
            "address": "192.0.2.10",
            "port": 22,
            "path": "/" + INSTANCE,
            "server_name": "ssh.example",
        },
    )
    request = browser_request(gateway, session)
    request.json = AsyncMock(return_value={"target": "node", "consoleType": "Serial"})
    gateway.sessions.create.return_value = session
    assert (await gateway.create(request)).status == 202
    secrets = gateway.sessions.install_secret.call_args.args[1]
    assert secrets == {
        "username": INSTANCE,
        "ssh-key": "fixture-tenant-key",
        "known_hosts": "verified-fixture-host",
    }
    target["instance"]["tenantId"] = "tenant-b"
    with pytest.raises(ValueError, match="mismatch"):
        await gateway.create(request)
    assert gateway.sessions.create.call_count == 1


async def test_serial_history_withdrawal_before_response(gateway, session, monkeypatch):
    target = gateway.targets["node"]
    target["binding"]["consoleType"] = "Serial"
    target.update(
        allocationID="allocation",
        grantRevision="1",
        grantExpiresAt=NOW + 60,
        historySubjects=["operator"],
    )
    session["spec"]["consoleType"] = "Serial"
    session["metadata"]["annotations"].update(
        {"consolekit.io/inventory-target": "node", "consolekit.io/allocation": "allocation"}
    )
    session["status"]["endpoint"].update(port=5901, transport="serial-gateway-v1")
    gateway.sessions.get.return_value = session
    request = browser_request(gateway, session)
    request.method = "GET"
    stream = asyncio.StreamReader()
    writer = Mock()

    async def receive_command(reader, writer, verb):
        # The UART buffer is already in flight when the portal withdraws history access.
        target["historySubjects"].clear()
        stream.feed_data(b"fixture-history")
        stream.feed_eof()

    monkeypatch.setattr(gateway, "serial_command", receive_command)
    monkeypatch.setattr(app.asyncio, "open_connection", AsyncMock(return_value=(stream, writer)))
    with pytest.raises(web.HTTPForbidden):
        await gateway.history(request)
    writer.close.assert_called_once()
