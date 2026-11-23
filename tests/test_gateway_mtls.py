import asyncio
import shutil
import ssl
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import ClientConnectionError, ClientSession, WSMsgType, web

from consolekit.client import ConsoleClient
from consolekit.core.kube import runtime_name, stable_name
from consolekit.gateway import app, mtls
from consolekit.gateway.auth import ATTACH_AUDIENCE, IDENTITY_AUDIENCE, issue, owner_id
from consolekit.runtime.rfb import VERSION
from tests.firmware.run import type_input
from tests.load import runtime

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
    runner = web.AppRunner(application, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls).start()
        yield f"https://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


def session_gateway():
    now = int(time.time())
    name, uid = stable_name("tls-fixture"), "fixture-uid"
    handler = app.Gateway(
        {"origin": ORIGIN, "namespace": "test", "entryPointRef": "inventory"},
        b"i" * 32,
        b"t" * 32,
        {
            name: {
                "metadata": {
                    "name": name,
                    "uid": uid,
                    "generation": 1,
                    "annotations": {"consolekit.io/owner": owner_id("fixture")},
                },
                "spec": {
                    "entryPointRef": "inventory",
                    "desiredState": "Open",
                    "accessMode": "ReadWrite",
                },
                "status": {
                    "phase": "Ready",
                    "sessionUID": uid,
                    "observedGeneration": 1,
                    "expiresAt": datetime.fromtimestamp(now + 30, UTC).isoformat(),
                    "endpoint": {"host": f"{runtime_name(uid)}.test.svc", "port": 5900},
                },
            },
        },
    )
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
