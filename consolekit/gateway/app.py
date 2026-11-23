"""Inventory Console API and byte-transparent WebSocket entry point for stock noVNC."""

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from aiohttp import WSMsgType, web
from kubernetes.client.exceptions import ApiException

from consolekit.core.kube import (
    Sessions,
    kube_call,
    read_credentials,
    ready,
    runtime_name,
    session_document,
    stable_name,
)
from consolekit.gateway.auth import ATTACH_AUDIENCE, IDENTITY_AUDIENCE, issue, owner_id, verify
from consolekit.gateway.mtls import configure as configure_mtls

LOG = logging.getLogger("consolekit.gateway")
NAME = re.compile(r"ck-[0-9a-f]{48}")
COOKIE = "__Host-consolekit"


@web.middleware
async def redacted_errors(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as error:
        response = web.Response(
            status=error.status, reason=error.reason, headers=error.headers, body=error.body
        )
    except ApiException as error:
        status = {403: 403, 404: 404, 409: 409}.get(error.status, 503)
        response = web.json_response({"error": "SessionRequestFailed"}, status=status)
    except (ValueError, TypeError):
        response = web.json_response({"error": "RequestInvalid"}, status=400)
    except Exception:  # noqa: BLE001
        LOG.error("RequestUnavailable")
        response = web.json_response({"error": "RequestUnavailable"}, status=503)
    if not response.prepared:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


class Gateway:
    def __init__(self, config, identity_key, ticket_key, sessions):
        self.origin = config["origin"]
        parsed = urlsplit(self.origin)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("origin must be one exact HTTPS origin")
        self.entry = config["entryPointRef"]
        self.namespace = config["namespace"]
        self.targets = config.get("targets", {})
        if min(len(identity_key), len(ticket_key)) < 32 or identity_key == ticket_key:
            raise ValueError("separate identity and ticket signing keys are required")
        self.identity_key = identity_key
        self.ticket_key = ticket_key
        self.sessions = sessions
        self.active_sockets = 0
        self.max_sockets = 16

    def identity(self, request, cookie_only=False):
        header = request.headers.get("Authorization", "")
        token = request.cookies.get(COOKIE, "")
        if not cookie_only and header.startswith("Bearer "):
            token = header[7:]
        elif (cookie_only or request.method not in ("GET", "HEAD")) and (
            request.headers.get("Origin") != self.origin
        ):
            raise web.HTTPForbidden()
        try:
            return verify(self.identity_key, token, IDENTITY_AUDIENCE)
        except ValueError:
            raise web.HTTPUnauthorized() from None

    async def owned(self, name, subject):
        if not isinstance(name, str) or NAME.fullmatch(name) is None:
            raise web.HTTPNotFound()
        session = await kube_call(self.sessions.get, name)
        if session["spec"]["entryPointRef"] != self.entry or session["metadata"].get(
            "annotations", {}
        ).get("consolekit.io/owner") != owner_id(subject):
            raise web.HTTPNotFound()
        return session

    async def create(self, request):
        actor = self.identity(request)
        payload = await request.json()
        if not isinstance(payload, dict) or payload.keys() - {
            "target",
            "accessMode",
            "durationSeconds",
        }:
            raise web.HTTPBadRequest()
        target_id = payload.get("target")
        if not isinstance(target_id, str):
            raise web.HTTPBadRequest()
        target = self.targets.get(target_id)
        if target is None or actor["sub"] not in target["subjects"]:
            raise web.HTTPNotFound()
        binding = target["binding"]
        if binding["entryPointRef"] != self.entry:
            raise web.HTTPForbidden()
        access = payload.get("accessMode", "ReadOnly")
        duration = payload.get("durationSeconds", binding["maxDurationSeconds"])
        if (
            access not in target["accessModes"]
            or type(duration) is not int
            or not 10 <= duration <= binding["maxDurationSeconds"]
        ):
            raise web.HTTPForbidden()
        key = request.headers.get("Idempotency-Key", "")
        if not 1 <= len(key) <= 128 or not key.isascii() or not key.isprintable():
            raise web.HTTPBadRequest()
        name = stable_name(self.entry, actor["sub"], key)
        doc = session_document(
            name, binding, access, duration, {"consolekit.io/owner": owner_id(actor["sub"])}
        )
        try:
            session = await kube_call(self.sessions.create, doc)
        except ValueError:
            raise web.HTTPConflict() from None
        if session.get("status", {}).get("phase") not in ("Closing", "Closed"):
            credentials = read_credentials(Path(target["credentialsDirectory"]))
            await kube_call(self.sessions.install_secret, session, credentials)
        return web.json_response(self.summary(session), status=202)

    def summary(self, session):
        status = session.get("status", {})
        return {
            "name": session["metadata"]["name"],
            "uid": session["metadata"]["uid"],
            "phase": status.get("phase", "Pending"),
            "reason": status.get("reason", "AwaitingReconcile"),
            "expiresAt": status.get("expiresAt"),
        }

    async def status(self, request):
        session = await self.owned(request.match_info["name"], self.identity(request)["sub"])
        return web.json_response(self.summary(session))

    async def close(self, request):
        session = await self.owned(request.match_info["name"], self.identity(request)["sub"])
        await kube_call(self.sessions.close, session)
        return web.json_response(self.summary(session), status=202)

    async def ticket(self, request):
        actor = self.identity(request)
        session = await self.owned(request.match_info["name"], actor["sub"])
        if not ready(session):
            raise web.HTTPConflict()
        expires = min(int(time.time()) + 45, actor["exp"], self.expiry(session))
        if expires <= time.time():
            raise web.HTTPConflict()
        token = issue(
            self.ticket_key,
            {
                "aud": ATTACH_AUDIENCE,
                "sub": actor["sub"],
                "exp": expires,
                "name": session["metadata"]["name"],
                "uid": session["metadata"]["uid"],
                "mode": session["spec"]["accessMode"],
                "entry": self.entry,
            },
        )
        path = "websockify?" + urlencode({"ticket": token})
        viewer = "/vnc.html?" + urlencode(
            {
                "autoconnect": "1",
                "path": path,
                "view_only": "1" if session["spec"]["accessMode"] == "ReadOnly" else "0",
            }
        )
        return web.json_response({"viewerURL": viewer, "expiresAt": expires})

    def expiry(self, session):
        return int(datetime.fromisoformat(session["status"]["expiresAt"]).timestamp())

    def validate_route(self, session, claims):
        if (
            not ready(session)
            or session["metadata"]["uid"] != claims["uid"]
            or session["spec"]["accessMode"] != claims["mode"]
            or time.time() >= self.expiry(session)
        ):
            raise web.HTTPForbidden()
        host = f"{runtime_name(claims['uid'])}.{self.namespace}.svc"
        endpoint = session["status"].get("endpoint", {})
        if endpoint.get("host") != host or endpoint.get("port") != 5900:
            raise web.HTTPForbidden()
        return host

    async def websocket(self, request):
        actor = self.identity(request, cookie_only=True)
        try:
            claims = verify(self.ticket_key, request.query.get("ticket", ""), ATTACH_AUDIENCE)
        except ValueError:
            raise web.HTTPForbidden() from None
        if claims["sub"] != actor["sub"] or claims.get("entry") != self.entry:
            raise web.HTTPForbidden()
        session = await self.owned(claims.get("name"), actor["sub"])
        host = self.validate_route(session, claims)
        if self.active_sockets >= self.max_sockets:
            raise web.HTTPServiceUnavailable()
        self.active_sockets += 1
        try:
            return await self.proxy(request, actor, claims, host, self.expiry(session))
        finally:
            self.active_sockets -= 1

    async def proxy(self, request, actor, claims, host, expires):
        socket = web.WebSocketResponse(
            protocols=("binary",), heartbeat=15, max_msg_size=1 << 20, compress=False
        )
        if not socket.can_prepare(request).ok:
            raise web.HTTPBadRequest()
        try:
            async with asyncio.timeout(4):
                reader, writer = await asyncio.open_connection(host, 5900)
        except (OSError, TimeoutError):
            raise web.HTTPServiceUnavailable() from None
        tasks = []
        try:
            await socket.prepare(request)

            async def inbound():
                async for message in socket:
                    if message.type != WSMsgType.BINARY:
                        return
                    writer.write(message.data)
                    await writer.drain()

            async def outbound():
                while data := await reader.read(65536):
                    await socket.send_bytes(data)

            async def authorize():
                while time.time() < min(expires, actor["exp"]):
                    await asyncio.sleep(2)
                    current = await self.owned(claims["name"], actor["sub"])
                    self.validate_route(current, claims)

            tasks = [asyncio.create_task(part()) for part in (inbound, outbound, authorize)]
            async with asyncio.timeout_at(
                asyncio.get_running_loop().time() + max(0, min(expires, actor["exp"]) - time.time())
            ):
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (ConnectionError, TimeoutError):
            pass
        finally:
            writer.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await socket.close()
        return socket


def application(handler, mode, *, peer_middleware=None, assets="/usr/share/novnc"):
    middlewares = [redacted_errors]
    if peer_middleware is not None:
        middlewares.append(peer_middleware)
    app = web.Application(client_max_size=8192, middlewares=middlewares)
    if mode == "api":
        app.router.add_post("/v1/sessions", handler.create)
        app.router.add_get("/v1/sessions/{name}", handler.status)
        app.router.add_delete("/v1/sessions/{name}", handler.close)
        app.router.add_post("/v1/sessions/{name}/ticket", handler.ticket)
    elif mode == "viewer":
        app.router.add_get("/websockify", handler.websocket)
        app.router.add_static("/", assets)
    else:
        raise ValueError("unapproved gateway mode")
    return app


def main():
    logging.basicConfig(level=logging.INFO)
    settings = json.loads(Path("/etc/consolekit/gateway.json").read_text())
    keys = Path("/var/run/consolekit/keys")
    handler = Gateway(
        settings,
        (keys / "identity-key").read_bytes(),
        (keys / "ticket-key").read_bytes(),
        Sessions(settings["namespace"]),
    )
    tls, middleware = None, None
    if "CONSOLEKIT_GATEWAY_MTLS_PEERS" in os.environ:
        tls, middleware = configure_mtls(
            Path("/var/run/consolekit/mtls"),
            json.loads(os.environ["CONSOLEKIT_GATEWAY_MTLS_PEERS"]),
        )
    app = application(
        handler, os.environ.get("CONSOLEKIT_GATEWAY_MODE", "api"), peer_middleware=middleware
    )
    web.run_app(app, port=8080, ssl_context=tls, access_log=None, print=None)
