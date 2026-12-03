# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import shutil
import ssl
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import ClientConnectionError, ClientSession, WSMsgType, WSServerHandshakeError, web

from bmc_console_kit.client import ConsoleClient
from bmc_console_kit.core.kube import runtime_name, stable_name
from bmc_console_kit.gateway import app, mtls
from bmc_console_kit.gateway.auth import ATTACH_AUDIENCE, IDENTITY_AUDIENCE, issue
from bmc_console_kit.runtime.rfb import VERSION
from tests.firmware.run import type_input
from tests.load import graphical_fixture, runtime

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl required")
ORIGIN = "https://console.example.test"
PEER = "edge.example.test"


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    work = tmp_path_factory.mktemp("peer-certs")
    (work / "ca.cnf").write_text(
        "[req]\ndistinguished_name=dn\n[dn]\n[ca]\n"
        "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n"
    )

    def openssl(*args):
        subprocess.run(
            ["openssl", *args],
            cwd=work,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=10,
        )

    def ca(name):
        openssl(
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "rsa:2048",
            "-days",
            "2",
            "-subj",
            f"/CN={name}",
            "-keyout",
            name + ".key",
            "-out",
            name + ".crt",
            "-config",
            "ca.cnf",
            "-extensions",
            "ca",
        )

    def leaf(name, issuer, san, use):
        openssl(
            "req",
            "-nodes",
            "-newkey",
            "rsa:2048",
            "-subj",
            f"/CN={PEER}",
            "-keyout",
            name + ".key",
            "-out",
            name + ".csr",
        )
        (work / (name + ".ext")).write_text(f"subjectAltName={san}\nextendedKeyUsage={use}\n")
        openssl(
            "x509",
            "-req",
            "-days",
            "1",
            "-in",
            name + ".csr",
            "-CA",
            issuer + ".crt",
            "-CAkey",
            issuer + ".key",
            "-CAcreateserial",
            "-extfile",
            name + ".ext",
            "-out",
            name + ".crt",
        )

    for issuer in ("old", "new", "untrusted"):
        ca(issuer)
    leaf("tls", "old", "IP:127.0.0.1", "serverAuth")
    leaf("client-old", "old", f"DNS:{PEER}", "clientAuth")
    leaf("client-new", "new", f"DNS:{PEER}", "clientAuth")
    leaf("client-other", "old", "DNS:other.example.test", "clientAuth")
    leaf("client-untrusted", "untrusted", f"DNS:{PEER}", "clientAuth")
    return work


def client_context(certificates: Path, name: str | None = None):
    tls = ssl.create_default_context(cafile=certificates / "old.crt")
    if name:
        tls.load_cert_chain(
            certificates / f"client-{name}.crt", certificates / f"client-{name}.key"
        )
    return tls


def server_context(certificates, tmp_path, issuers):
    for name in ("tls.crt", "tls.key"):
        (tmp_path / name).write_bytes((certificates / name).read_bytes())
    (tmp_path / "ca.crt").write_bytes(
        b"".join((certificates / f"{issuer}.crt").read_bytes() for issuer in issuers)
    )
    return mtls.configure(tmp_path, [PEER])


@asynccontextmanager
async def serve(application, tls):
    runner = web.AppRunner(application, access_log=None, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls).start()
        yield f"https://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


def session_gateway():
    now = int(time.time())
    name, uid = stable_name("tls-fixture"), "fixture-uid"
    sessions = {}
    handler = app.Gateway(
        {"origin": ORIGIN, "namespace": "test", "entryPointRef": "inventory"},
        b"i" * 32,
        b"t" * 32,
        sessions,
    )
    sessions[name] = graphical_fixture(handler, name, uid, "ReadWrite")
    sessions[name]["status"] = {
        "phase": "Ready",
        "sessionUID": uid,
        "observedGeneration": 1,
        "expiresAt": datetime.fromtimestamp(now + 30, UTC).isoformat(),
        "endpoint": {"host": f"{runtime_name(uid)}.test.svc", "port": 5900},
    }
    identity = issue(
        handler.identity_key, {"aud": IDENTITY_AUDIENCE, "exp": now + 30, "sub": "fixture"}
    )
    ticket = issue(
        handler.ticket_key,
        {
            "aud": ATTACH_AUDIENCE,
            "exp": now + 20,
            "sub": "fixture",
            "name": name,
            "uid": uid,
            "entry": "inventory",
            "mode": "ReadWrite",
        },
    )
    return handler, name, identity, ticket


def serial_binding(session, backend="serial-tcp", **settings):
    binding = {
        "entryPointRef": "inventory",
        "consoleType": "Serial",
        "sourceRef": {"kind": "inventory", "deploymentID": "site", "resourceID": "uart"},
        "targetRef": {"authorityRef": "site", "id": "uart"},
        "profileRef": "host-uart",
        "backend": backend,
        **settings,
    }
    session["spec"].update(
        consoleType="Serial",
        sourceRef=binding["sourceRef"].copy(),
        targetRef=binding["targetRef"].copy(),
        profileRef=binding["profileRef"],
        backendRef={"name": backend},
    )
    return binding


async def test_peer_tls_rotation_and_site_identity_remain_independent(certificates, tmp_path):
    handler, name, identity, _ = session_gateway()
    for issuers, clients in ((("old", "new"), ("old", "new")), (("new",), ("new",))):
        tls, middleware = server_context(certificates, tmp_path, issuers)
        async with serve(
            app.application(handler, "api", peer_middleware=middleware), tls
        ) as origin:

            def check_sdk(client_name):
                with ConsoleClient(
                    origin, identity, tls=client_context(certificates, client_name)
                ) as api:
                    assert api.status(name)["phase"] == "Ready"

            for client_name in clients:
                await asyncio.to_thread(check_sdk, client_name)

            async with ClientSession() as client:
                path = f"{origin}/v1/sessions/{name}"
                async with client.get(path, ssl=client_context(certificates, "new")) as res:
                    assert res.status == 401
                if issuers == ("old", "new"):
                    async with client.get(path, ssl=client_context(certificates, "other")) as res:
                        assert res.status == 403
                invalid_peers = (None, "untrusted") if len(issuers) == 2 else ("old",)
                for invalid in invalid_peers:
                    with pytest.raises(ClientConnectionError):
                        async with client.get(path, ssl=client_context(certificates, invalid)):
                            pytest.fail("unexpected peer TLS connection")


@pytest.mark.parametrize("interval", [250, 750])
async def test_peer_tls_viewer_detach_cancels_paced_keys(
    certificates, tmp_path, monkeypatch, interval
):
    handler, _, identity, ticket = session_gateway()
    tls, middleware = server_context(certificates, tmp_path, ["new"])
    async with runtime("rfb-fixture", interval=interval) as (port, fixture, session):

        async def dial(host, service_port):
            assert host.endswith(".test.svc") and service_port == 5900
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(
            app, "asyncio", SimpleNamespace(**{**vars(asyncio), "open_connection": dial})
        )
        application = app.application(
            handler, "viewer", peer_middleware=middleware, assets=tmp_path
        )
        async with serve(application, tls) as origin, ClientSession() as client:
            async with asyncio.timeout(5):
                async with client.ws_connect(
                    origin + "/websockify",
                    params={"ticket": ticket},
                    headers={"Origin": ORIGIN, "Cookie": f"{app.COOKIE}={identity}"},
                    protocols=("binary",),
                    ssl=client_context(certificates, "new"),
                ) as ws:

                    async def receive():
                        msg = await ws.receive()
                        assert msg.type == WSMsgType.BINARY
                        return msg.data

                    assert await receive() == VERSION
                    await ws.send_bytes(VERSION)
                    assert await receive() == b"\x01\x01"
                    await ws.send_bytes(b"\x01")
                    assert await receive() == bytes(4)
                    await ws.send_bytes(b"\x01")
                    assert len(await receive()) >= 24
                    await type_input(ws.send_bytes, "KIT")
                    async with fixture.changed:
                        await fixture.changed.wait_for(lambda: fixture.text == "K")
                await session.idle.wait()
                assert fixture.text == "K"
                assert session.safe_to_attach


def test_peer_allowlist_rejects_missing_and_wildcard_names(tmp_path):
    for invalid in ([], ["*.example.test"], ["edge.example.test."], "edge.example.test"):
        with pytest.raises(ValueError, match="mTLS"):
            mtls.configure(tmp_path, invalid)


async def test_graphical_revocation_disconnects_open_viewer(certificates, tmp_path, monkeypatch):
    handler, name, identity, ticket = session_gateway()
    tls, middleware = server_context(certificates, tmp_path, ["new"])
    async with runtime("rfb-fixture") as (port, _, session):

        async def dial(host, service_port):
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(
            app, "asyncio", SimpleNamespace(**{**vars(asyncio), "open_connection": dial})
        )
        viewer = app.application(handler, "viewer", peer_middleware=middleware, assets=tmp_path)
        async with serve(viewer, tls) as origin, ClientSession() as client:
            options = {
                "params": {"ticket": ticket},
                "protocols": ("binary",),
                "headers": {"Origin": ORIGIN, "Cookie": f"{app.COOKIE}={identity}"},
                "ssl": client_context(certificates, "new"),
            }
            async with client.ws_connect(origin + "/websockify", **options) as ws:
                assert (await ws.receive(timeout=3)).data == VERSION
                handler.targets[name]["subjects"].clear()
                assert (await ws.receive(timeout=5)).type == WSMsgType.CLOSE
            with pytest.raises(WSServerHandshakeError) as denied:
                await client.ws_connect(origin + "/websockify", **options)
            assert denied.value.status == 403
            await asyncio.wait_for(session.idle.wait(), 3)


@pytest.mark.parametrize("withdrawal", ["revoke", "reassign", "handoff", "expire", "unreadable"])
async def test_serial_mtls_tickets_and_live_grants(certificates, tmp_path, monkeypatch, withdrawal):
    from tests.test_serial import target

    handler, name, identity, _ = session_gateway()
    stored = handler.sessions[name]
    stored["spec"]["consoleType"] = "Serial"
    stored["status"]["endpoint"].update(port=5901, transport="serial-gateway-v1")
    stored["metadata"]["annotations"].update(
        {"consolekit.io/inventory-target": "uart", "consolekit.io/allocation": "one"}
    )
    authz = {
        "binding": serial_binding(stored),
        "allocationID": "one",
        "subjects": ["fixture", "observer"],
        "writer": "fixture",
        "accessModes": ["ReadWrite", "ReadOnly"],
        "grantRevision": "1",
        "historySubjects": ["fixture"],
        "grantExpiresAt": int(time.time()) + 60,
    }
    handler.settings_path = tmp_path / "gateway.json"

    def publish_grant():
        replacement = tmp_path / "next-config"
        replacement.write_text(json.dumps({"targets": {"uart": authz}}))
        replacement.replace(handler.settings_path)

    publish_grant()
    tls, middleware = server_context(certificates, tmp_path, ["old", "new"])
    api_app = app.application(handler, "api", peer_middleware=middleware)
    viewer_app = app.application(handler, "viewer", peer_middleware=middleware, assets=tmp_path)
    peer = client_context(certificates, "new")

    def headers(token):
        return {"Origin": ORIGIN, "Cookie": f"{app.COOKIE}={token}"}

    observer = issue(
        handler.identity_key,
        {"aud": IDENTITY_AUDIENCE, "sub": "observer", "exp": int(time.time()) + 30},
    )
    async with target(retention=10) as (session, port, connections):

        async def dial(host, service_port):
            assert host.endswith(".test.svc") and service_port == 5901
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(
            app, "asyncio", SimpleNamespace(**{**vars(asyncio), "open_connection": dial})
        )
        async with (
            serve(api_app, tls) as api,
            serve(viewer_app, tls) as viewer,
            ClientSession() as client,
        ):
            url = f"{api}/v1/sessions/{name}/ticket"
            async with client.post(url, headers=headers(identity), ssl=peer) as res:
                assert res.status == 200
                ticket = await res.json()
            async with client.post(url, headers=headers(observer), ssl=peer) as res:
                read_ticket = await res.json()
                assert read_ticket["accessMode"] == "ReadOnly"
            stream = viewer + ticket["websocketPath"]
            async with client.get(stream, headers=headers(observer), ssl=peer) as res:
                assert res.status == 403
            with pytest.raises(ClientConnectionError):
                await client.get(
                    stream, headers=headers(identity), ssl=client_context(certificates, None)
                )
            async with (
                client.ws_connect(stream, headers=headers(identity), ssl=peer) as writer,
                client.ws_connect(
                    viewer + read_ticket["websocketPath"], headers=headers(observer), ssl=peer
                ) as watcher,
            ):
                host, out = await connections.get()
                try:
                    await watcher.send_bytes(b"terminal-reply")
                    await writer.send_bytes(b"\r\x03")
                    assert await asyncio.wait_for(host.readexactly(2), 2) == b"\r\x03"
                    out.write(b"boot")
                    await out.drain()
                    assert await writer.receive_bytes() == await watcher.receive_bytes() == b"boot"
                    hist = f"{viewer}/serial/history/{name}"
                    async with client.get(hist, headers=headers(identity), ssl=peer) as res:
                        assert await res.read() == b"boot"
                    async with client.get(hist, headers=headers(observer), ssl=peer) as res:
                        assert res.status == 403
                    async with client.delete(hist, headers=headers(identity), ssl=peer) as res:
                        assert res.status == 200
                    start = time.monotonic()
                    if withdrawal == "revoke":
                        authz["subjects"].remove("fixture")
                    elif withdrawal == "handoff":
                        authz.update(writer="observer", grantRevision="2")
                    elif withdrawal == "expire":
                        authz["grantExpiresAt"] = int(time.time())
                    elif withdrawal == "reassign":
                        authz["allocationID"] = "two"
                    if withdrawal == "unreadable":
                        handler.settings_path.write_text("{")
                    else:
                        publish_grant()
                    assert (await asyncio.wait_for(writer.receive(), 4)).type in (
                        WSMsgType.CLOSE,
                        WSMsgType.CLOSED,
                    )
                    assert time.monotonic() - start < 4
                    async with client.get(stream, headers=headers(identity), ssl=peer) as res:
                        assert res.status == (503 if withdrawal == "unreadable" else 403)
                finally:
                    out.close()
        await asyncio.wait_for(session.idle.wait(), 3)
        assert session.safe_to_attach


async def exercise_duplex_terminal(master, host, out):
    import os
    import statistics

    tty = asyncio.StreamReader()
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(tty), os.fdopen(os.dup(master), "rb", buffering=0)
    )
    block = bytes(range(256)) * 256
    timings = []
    start = time.perf_counter()
    try:
        for i in range(64):
            marker = i.to_bytes(4, "big")
            out.write(marker)
            await out.drain()
            assert await tty.readexactly(4) == marker
            key = f"k{i:02}".encode()
            pressed = time.perf_counter()
            os.write(master, key)
            out.write(block)
            await out.drain()
            assert await host.readexactly(len(key)) == key
            timings.append((time.perf_counter() - pressed) * 1000)
            assert await tty.readexactly(len(block)) == block
    finally:
        transport.close()
    elapsed = time.perf_counter() - start
    print(
        f"PTY and mTLS, 4 MiB, 64 keys: {4 / elapsed:.1f} MiB/s, "
        f"key-to-UART p95 {statistics.quantiles(timings, n=100, method='inclusive')[94]:.3f} ms"
    )


@pytest.mark.parametrize(
    "scenario", ["interactive", "readonly", "redirected", "blocked-signal", "mixed"]
)
async def test_installed_serial_cli_attaches_with_bearer_and_restores_tty(
    certificates, tmp_path, monkeypatch, scenario
):
    import os
    import pty
    import select
    import sys
    import termios
    from contextlib import AsyncExitStack

    from tests.test_serial import target

    handler, name, identity, _ = session_gateway()
    record = handler.sessions[name]
    record["spec"]["consoleType"] = "Serial"
    if scenario == "readonly":
        record["spec"]["accessMode"] = "ReadOnly"
    record["metadata"]["annotations"].update(
        {"consolekit.io/inventory-target": "uart", "consolekit.io/allocation": "one"}
    )
    record["status"]["endpoint"].update(port=5901, transport="serial-gateway-v1")
    handler.targets["uart"] = {
        "binding": serial_binding(record),
        "subjects": ["fixture"],
        "accessModes": ["ReadOnly", "ReadWrite"],
        "allocationID": "one",
        "grantRevision": "1",
        "grantExpiresAt": int(time.time()) + 50,
    }
    tls, middleware = server_context(certificates, tmp_path, ["new"])
    app_for_test = app.application(handler, "api", peer_middleware=middleware)
    app_for_test.router.add_get("/serial", handler.websocket)
    identity_file = tmp_path / "credential"
    identity_file.write_text(identity)
    master, slave = pty.openpty()
    before = termios.tcgetattr(slave)
    async with target() as (_session, port, connections):

        async def dial(host, requested):
            assert host.endswith(".svc") and requested == 5901
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(
            app, "asyncio", SimpleNamespace(**{**vars(asyncio), "open_connection": dial})
        )
        async with serve(app_for_test, tls) as origin, AsyncExitStack() as outputs:
            handler.origin = origin
            stdout = slave
            if scenario == "redirected":
                stdout = outputs.enter_context((tmp_path / "uart.bin").open("wb"))
            elif scenario == "blocked-signal":
                receive_fd, output_fd = os.pipe()
                outputs.callback(os.close, receive_fd)
                stdout = outputs.enter_context(os.fdopen(output_fd, "wb"))
            stdout_fd = stdout if isinstance(stdout, int) else stdout.fileno()
            original_blocking = os.get_blocking(stdout_fd)
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "bmc_console_kit.cli",
                "attach",
                name,
                "--origin",
                origin,
                "--identity-file",
                str(identity_file),
                "--ca",
                str(certificates / "old.crt"),
                "--client-cert",
                str(certificates / "client-new.crt"),
                "--client-key",
                str(certificates / "client-new.key"),
                stdin=slave,
                stdout=stdout,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                async with asyncio.timeout(8):
                    host, out = await connections.get()
                    outputs.callback(out.close)
                    while termios.tcgetattr(slave)[3] & termios.ICANON:
                        await asyncio.sleep(0.01)
                    if scenario == "blocked-signal":
                        out.write(b"x" * 65536)
                        await out.drain()
                        while not select.select([receive_fd], [], [], 0)[0]:
                            await asyncio.sleep(0.01)
                        proc.terminate()
                    else:
                        if scenario == "mixed":
                            await exercise_duplex_terminal(master, host, out)
                        if scenario == "redirected":
                            out.write(b"uart\x00\xff\r\n")
                            await out.drain()
                            while (tmp_path / "uart.bin").stat().st_size != 8:
                                assert proc.returncode is None
                                await asyncio.sleep(0.01)
                        os.write(master, b"ABC\r\x03")
                        if scenario == "readonly":
                            with pytest.raises(TimeoutError):
                                await asyncio.wait_for(host.read(1), 0.1)
                        else:
                            assert await host.readexactly(5) == b"ABC\r\x03"
                        os.write(master, b"\x1d")
                    assert await proc.wait() == 0
                    assert termios.tcgetattr(slave) == before
                    assert os.get_blocking(stdout_fd) == original_blocking
                    if scenario == "redirected":
                        assert (tmp_path / "uart.bin").read_bytes() == b"uart\x00\xff\r\n"
                        assert json.loads(await proc.stderr.read()) == {"detached": True}
                    assert await host.read() == b""
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                os.close(master)
                os.close(slave)


@pytest.mark.parametrize("change", ["delegation-withdrawn", "instance-reassigned"])
async def test_nico_portal_revocation_closes_actual_tenant_ssh(
    certificates, tmp_path, monkeypatch, change
):
    from dataclasses import asdict

    from bmc_console_kit.backends.serial import NICoSSH
    from tests.test_serial import INSTANCE, target, tenant_ssh

    handler, name, identity, _ = session_gateway()
    row = handler.sessions[name]
    row["spec"]["consoleType"] = "Serial"
    row["status"]["endpoint"].update(port=5901, transport="serial-gateway-v1")
    row["metadata"]["annotations"].update(
        {"consolekit.io/inventory-target": "uart", "consolekit.io/allocation": INSTANCE}
    )
    tls, middleware = server_context(certificates, tmp_path, ["new"])
    peer = client_context(certificates, "new")
    headers = {"Origin": ORIGIN, "Cookie": f"{app.COOKIE}={identity}"}
    async with tenant_ssh() as (ep, credentials, detached), target() as (session, port, _):
        session.backend = NICoSSH(ep, credentials)
        grant = handler.targets["uart"] = {
            "binding": serial_binding(row, "nico-ssh", endpoint=asdict(ep)),
            "instance": {
                "id": INSTANCE,
                "tenantId": "tenant-a",
                "serialConsoleUrl": f"ssh://{INSTANCE}@127.0.0.1:{ep.port}",
            },
            "tenantID": "tenant-a",
            "allocationID": INSTANCE,
            "subjects": ["fixture"],
            "writer": "fixture",
            "accessModes": ["ReadWrite"],
            "grantRevision": "1",
            "grantExpiresAt": int(time.time()) + 45,
        }

        async def dial(host, service_port):
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(
            app, "asyncio", SimpleNamespace(**{**vars(asyncio), "open_connection": dial})
        )
        async with (
            serve(app.application(handler, "api", peer_middleware=middleware), tls) as api,
            serve(
                app.application(handler, "viewer", peer_middleware=middleware, assets=tmp_path), tls
            ) as viewer,
            ClientSession(headers=headers) as client,
        ):
            async with client.post(f"{api}/v1/sessions/{name}/ticket", ssl=peer) as result:
                assert result.status == 200
                path = (await result.json())["websocketPath"]
            async with client.ws_connect(viewer + path, ssl=peer) as ws:
                await ws.send_bytes(b"RECOVERY\r\x03")
                assert await ws.receive_bytes() == b"RECOVERY\r\x03"
                if change == "delegation-withdrawn":
                    grant["subjects"].clear()
                else:
                    grant["allocationID"] = "00000000-0000-4000-8000-000000000002"
                assert (await asyncio.wait_for(ws.receive(), 4)).type in (
                    WSMsgType.CLOSE,
                    WSMsgType.CLOSED,
                )
                await asyncio.wait_for(detached.wait(), 2)
            async with client.get(viewer + path, ssl=peer) as denied:
                assert denied.status == 403


@pytest.mark.parametrize("mode", ["api", "viewer"])
async def test_edge_verifies_destination_chain_and_name(certificates, tmp_path, mode):
    handler, _, _, _ = session_gateway()
    tls, middleware = server_context(certificates, tmp_path, ["old"])
    untrusted_server = ssl.create_default_context(cafile=certificates / "untrusted.crt")
    untrusted_server.load_cert_chain(
        certificates / "client-old.crt", certificates / "client-old.key"
    )
    async with (
        serve(
            app.application(handler, mode, peer_middleware=middleware, assets=tmp_path), tls
        ) as origin,
        ClientSession() as edge,
    ):
        with pytest.raises(ClientConnectionError):
            await edge.get(origin, ssl=untrusted_server)
        with pytest.raises(ClientConnectionError):
            await edge.get(
                origin,
                ssl=client_context(certificates, "old"),
                server_hostname="different.example.test",
            )


@pytest.mark.parametrize("change", ["grant", "target"])
async def test_serial_attach_rechecks_policy_after_slow_upstream_open(
    certificates, tmp_path, monkeypatch, change
):
    from tests.test_serial import target

    handler, name, identity, _ = session_gateway()
    session = handler.sessions[name]
    session["metadata"]["annotations"].update(
        {"consolekit.io/inventory-target": "uart", "consolekit.io/allocation": "one"}
    )
    session["status"]["endpoint"].update(port=5901, transport="serial-gateway-v1")
    grant = handler.targets["uart"] = {
        "binding": serial_binding(session),
        "subjects": ["fixture"],
        "accessModes": ["ReadWrite"],
        "allocationID": "one",
        "grantRevision": "1",
        "grantExpiresAt": int(time.time()) + 60,
    }
    tls, middleware = server_context(certificates, tmp_path, ["new"])
    peer = client_context(certificates, "new")
    headers = {"Origin": ORIGIN, "Cookie": f"{app.COOKIE}={identity}"}
    async with target() as (runtime, port, connections):
        original_open = runtime.backend.open
        opening = asyncio.Event()
        release = asyncio.Event()

        async def delayed_open():
            opening.set()
            await release.wait()
            return await original_open()

        runtime.backend.open = delayed_open

        async def dial(host, service_port):
            assert service_port == 5901
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(
            app, "asyncio", SimpleNamespace(**{**vars(asyncio), "open_connection": dial})
        )
        async with (
            serve(app.application(handler, "api", peer_middleware=middleware), tls) as api,
            serve(
                app.application(handler, "viewer", peer_middleware=middleware, assets=tmp_path), tls
            ) as viewer,
            ClientSession(headers=headers) as client,
            asyncio.timeout(8),
        ):
            async with client.post(f"{api}/v1/sessions/{name}/ticket", ssl=peer) as response:
                assert response.status == 200
                path = (await response.json())["websocketPath"]
            connecting = asyncio.ensure_future(client.ws_connect(viewer + path, ssl=peer))
            try:
                await opening.wait()
                if change == "grant":
                    grant["subjects"].clear()
                else:
                    grant["binding"]["targetRef"]["id"] = "replacement"
                release.set()
                with pytest.raises(WSServerHandshakeError) as error:
                    await connecting
                assert error.value.status == 403
                reader, host_writer = await connections.get()
                try:
                    assert await reader.read() == b""
                finally:
                    host_writer.close()
                    await host_writer.wait_closed()
                await runtime.idle.wait()
                assert runtime.safe_to_attach
            finally:
                release.set()
                connecting.cancel()
                await asyncio.gather(connecting, return_exceptions=True)


async def test_serial_mtls_echo_latency(certificates, tmp_path, monkeypatch):
    import statistics

    from tests.test_serial import target

    handler, name, identity, _ = session_gateway()
    record = handler.sessions[name]
    record["metadata"]["annotations"].update(
        {"consolekit.io/inventory-target": "uart", "consolekit.io/allocation": "one"}
    )
    record["status"]["endpoint"].update(port=5901, transport="serial-gateway-v1")
    handler.targets["uart"] = {
        "binding": serial_binding(record),
        "subjects": ["fixture"],
        "accessModes": ["ReadWrite"],
        "allocationID": "one",
        "grantRevision": "1",
        "grantExpiresAt": int(time.time()) + 30,
    }
    tls, middleware = server_context(certificates, tmp_path, ["new"])
    peer = client_context(certificates, "new")
    headers = {"Origin": ORIGIN, "Cookie": f"{app.COOKIE}={identity}"}
    async with target() as (runtime, port, connections):

        async def dial(host, service_port):
            assert host.endswith(".test.svc") and service_port == 5901
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(
            app, "asyncio", SimpleNamespace(**{**vars(asyncio), "open_connection": dial})
        )
        viewer_app = app.application(handler, "viewer", peer_middleware=middleware, assets=tmp_path)
        api_app = app.application(handler, "api", peer_middleware=middleware)
        async with (
            serve(api_app, tls) as api,
            serve(viewer_app, tls) as viewer,
            ClientSession(headers=headers) as client,
            asyncio.timeout(8),
        ):
            async with client.post(f"{api}/v1/sessions/{name}/ticket", ssl=peer) as response:
                assert response.status == 200
                ticket = await response.json()
            async with client.ws_connect(viewer + ticket["websocketPath"], ssl=peer) as ws:
                host, out = await connections.get()
                timings = []
                try:
                    for counter in range(300):
                        data = counter.to_bytes(4, "big")
                        started = time.perf_counter_ns()
                        await ws.send_bytes(data)
                        payload = await host.readexactly(len(data))
                        out.write(payload)
                        await out.drain()
                        assert await ws.receive_bytes() == data
                        timings.append((time.perf_counter_ns() - started) / 1e6)
                finally:
                    out.close()
                    await out.wait_closed()
                p95 = statistics.quantiles(timings, n=100)[94]
                print(
                    f"mTLS serial echo 300 samples, median {statistics.median(timings):.3f} ms, p95 {p95:.3f} ms"
                )
            await runtime.idle.wait()
            assert runtime.safe_to_attach
