# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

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

from bmc_console_kit.core.kube import (
    Sessions,
    kube_call,
    read_credentials,
    ready,
    runtime_name,
    session_document,
    stable_name,
)
from bmc_console_kit.gateway.auth import ATTACH_AUDIENCE, IDENTITY_AUDIENCE, issue, owner_id, verify
from bmc_console_kit.gateway.mtls import configure as configure_mtls
from bmc_console_kit.runtime.serial import HISTORY, LIMIT, OK, PURGE, READ, WRITE

LOG = logging.getLogger("bmc_console_kit.gateway")
NAME = re.compile(r"ck-[0-9a-f]{48}")
COOKIE = "__Host-consolekit"


def _file_revision(settings):
    stat = os.fstat(settings.fileno())
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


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
        self.settings_path = None
        self._inventory_revision = None
        self.active_sockets = 0
        self.max_sockets = 16

    def inventory(self):
        if self.settings_path is None:
            return self.targets
        # Open on every check so a Secret projection switch takes effect immediately.
        # Identify the opened file, including in-place edits with unchanged length.
        with self.settings_path.open("rb") as settings:
            current = _file_revision(settings)
            if current != self._inventory_revision:
                try:
                    targets = json.load(settings)["targets"]
                except (ValueError, KeyError, TypeError) as error:
                    raise RuntimeError("InventoryUnavailable") from error
                if not isinstance(targets, dict) or _file_revision(settings) != current:
                    raise RuntimeError("InventoryUnavailable")
                self.targets = targets
                self._inventory_revision = current
        return self.targets

    def serial_policy(self, target, subject, owner):
        if not target or time.time() >= target.get("grantExpiresAt", 0):
            raise web.HTTPForbidden()
        if (
            not target.get("allocationID")
            or not target.get("grantRevision")
            or subject not in target["subjects"]
        ):
            raise web.HTTPForbidden()
        if target["binding"]["backend"] == "nico-ssh":
            from bmc_console_kit.backends.serial import nico_login

            nico_login(
                target["instance"],
                target["allocationID"],
                target["tenantID"],
                target["binding"]["endpoint"],
            )
        writer = target.get("writer")
        may_write = subject == writer if writer is not None else owner
        return "ReadWrite" if may_write and "ReadWrite" in target["accessModes"] else "ReadOnly"

    async def viewable(self, name, subject):
        if not isinstance(name, str) or NAME.fullmatch(name) is None:
            raise web.HTTPNotFound()
        session = await kube_call(self.sessions.get, name)
        spec = session["spec"]
        meta = session["metadata"].get("annotations", {})
        owner = meta.get("consolekit.io/owner") == owner_id(subject)
        if spec["entryPointRef"] != self.entry:
            raise web.HTTPNotFound()
        kind = spec.get("consoleType", "Graphical")
        if kind == "Graphical" and not owner:
            raise web.HTTPNotFound()
        target = self.inventory().get(meta.get("consolekit.io/inventory-target"))
        if not target:
            raise web.HTTPForbidden()
        binding = target["binding"]
        if (
            binding.get("consoleType", "Graphical") != kind
            or binding.get("entryPointRef") != self.entry
            or binding.get("targetRef") != spec.get("targetRef")
            or binding.get("sourceRef") != spec.get("sourceRef")
            or binding.get("profileRef") != spec.get("profileRef")
            or binding["backend"] != spec["backendRef"]["name"]
        ):
            raise web.HTTPForbidden()
        if kind == "Graphical":
            if subject not in target["subjects"] or spec["accessMode"] not in target["accessModes"]:
                raise web.HTTPForbidden()
            return session, spec["accessMode"], None
        if target.get("allocationID") != meta.get("consolekit.io/allocation"):
            raise web.HTTPForbidden()
        role = self.serial_policy(target, subject, owner)
        if spec["accessMode"] == "ReadOnly" or "ReadWrite" not in target["accessModes"]:
            role = "ReadOnly"
        if role not in target["accessModes"]:
            raise web.HTTPForbidden()
        return session, role, target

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
            "consoleType",
        }:
            raise web.HTTPBadRequest()
        target_id = payload.get("target")
        if not isinstance(target_id, str):
            raise web.HTTPBadRequest()
        target = self.inventory().get(target_id)
        if target is None or actor["sub"] not in target["subjects"]:
            raise web.HTTPNotFound()
        binding = target["binding"]
        if binding["entryPointRef"] != self.entry:
            raise web.HTTPForbidden()
        kind = payload.get("consoleType", "Graphical")
        if kind not in ("Graphical", "Serial") or kind != binding.get("consoleType", "Graphical"):
            raise web.HTTPForbidden()
        annotations = {
            "consolekit.io/owner": owner_id(actor["sub"]),
            "consolekit.io/inventory-target": target_id,
        }
        access = payload.get("accessMode", "ReadOnly")
        if kind == "Serial":
            role = self.serial_policy(target, actor["sub"], True)
            if access == "ReadWrite" and role != access:
                raise web.HTTPForbidden()
            annotations["consolekit.io/allocation"] = target["allocationID"]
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
        doc = session_document(name, binding, access, duration, annotations)
        try:
            session = await kube_call(self.sessions.create, doc)
        except ValueError:
            raise web.HTTPConflict() from None
        if session.get("status", {}).get("phase") not in ("Closing", "Closed"):
            credentials = read_credentials(Path(target["credentialsDirectory"]))
            if kind == "Serial" and binding["backend"] == "nico-ssh":
                credentials = {
                    "username": target["allocationID"],
                    "ssh-key": credentials["ssh-key"],
                    "known_hosts": credentials["known_hosts"],
                }
            await kube_call(self.sessions.install_secret, session, credentials)
        return web.json_response(self.summary(session), status=202)

    def summary(self, session):
        status = session.get("status", {})
        return {
            "name": session["metadata"]["name"],
            "uid": session["metadata"]["uid"],
            "consoleType": session["spec"].get("consoleType", "Graphical"),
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
        session, role, target = await self.viewable(request.match_info["name"], actor["sub"])
        if not ready(session):
            raise web.HTTPConflict()
        expires = min(int(time.time()) + 45, actor["exp"], self.expiry(session))
        if target:
            expires = min(expires, target["grantExpiresAt"])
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
                "mode": role,
                "kind": session["spec"].get("consoleType", "Graphical"),
                "entry": self.entry,
                "revision": target["grantRevision"] if target else None,
            },
        )
        if session["spec"].get("consoleType") == "Serial":
            return web.json_response(
                {
                    "websocketPath": "/serial?" + urlencode({"ticket": token}),
                    "accessMode": role,
                    "expiresAt": expires,
                }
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
            or claims.get("kind", "Graphical") != session["spec"].get("consoleType", "Graphical")
            or (
                session["spec"]["accessMode"] != claims["mode"]
                and not (claims.get("kind") == "Serial" and claims["mode"] == "ReadOnly")
            )
            or time.time() >= self.expiry(session)
        ):
            raise web.HTTPForbidden()
        host = f"{runtime_name(claims['uid'])}.{self.namespace}.svc"
        endpoint = session["status"].get("endpoint", {})
        serial = claims.get("kind") == "Serial"
        if (
            endpoint.get("host") != host
            or endpoint.get("port") != (5901 if serial else 5900)
            or (serial and endpoint.get("transport") != "serial-gateway-v1")
        ):
            raise web.HTTPForbidden()
        if not serial and endpoint.get("transport", "rfb-3.8-none") != "rfb-3.8-none":
            raise web.HTTPForbidden()
        return host

    async def attach_route(self, actor, claims):
        session, role, target = await self.viewable(claims.get("name"), actor["sub"])
        if role != claims["mode"] or (target and target["grantRevision"] != claims.get("revision")):
            raise web.HTTPForbidden()
        deadline = self.expiry(session)
        if target:
            deadline = min(deadline, target["grantExpiresAt"])
        return self.validate_route(session, claims), deadline

    async def websocket(self, request):
        serial_route = getattr(request, "path", None) == "/serial"
        if serial_route and request.headers.get("Origin") not in (None, self.origin):
            raise web.HTTPForbidden()
        actor = self.identity(
            request, cookie_only=not serial_route or not request.headers.get("Authorization")
        )
        try:
            claims = verify(self.ticket_key, request.query.get("ticket", ""), ATTACH_AUDIENCE)
        except ValueError:
            raise web.HTTPForbidden() from None
        if claims["sub"] != actor["sub"] or claims.get("entry") != self.entry:
            raise web.HTTPForbidden()
        if (claims.get("kind") == "Serial") != serial_route:
            raise web.HTTPForbidden()
        host, deadline = await self.attach_route(actor, claims)
        if self.active_sockets >= self.max_sockets:
            raise web.HTTPServiceUnavailable()
        self.active_sockets += 1
        try:
            return await self.proxy(request, actor, claims, host, deadline)
        finally:
            self.active_sockets -= 1

    @staticmethod
    async def serial_command(reader, writer, verb):
        try:
            async with asyncio.timeout(11):
                writer.write(verb)
                await writer.drain()
                if await reader.readexactly(len(OK)) != OK:
                    raise web.HTTPConflict()
        except (EOFError, OSError, TimeoutError):
            raise web.HTTPConflict() from None

    async def history_route(self, name, actor):
        session, role, target = await self.viewable(name, actor["sub"])
        if session["spec"].get("consoleType") != "Serial":
            raise web.HTTPNotFound()
        if actor["sub"] not in target.get("historySubjects", []) or time.time() >= actor["exp"]:
            raise web.HTTPForbidden()
        uid = session["metadata"]["uid"]
        host = self.validate_route(session, {"uid": uid, "kind": "Serial", "mode": role})
        return host, uid, target["grantRevision"]

    async def history(self, request):
        actor = self.identity(request)
        name = request.match_info["name"]
        route = await self.history_route(name, actor)
        host, uid, _ = route
        async with asyncio.timeout(5):
            reader, writer = await asyncio.open_connection(host, 5901)
            try:
                verb = PURGE if request.method == "DELETE" else HISTORY
                await self.serial_command(reader, writer, verb)
                output = bytearray()
                while block := await reader.read(16384):
                    output.extend(block)
                    if len(output) > LIMIT:
                        raise web.HTTPBadGateway()
            finally:
                writer.close()
        if await self.history_route(name, actor) != route:
            raise web.HTTPForbidden()
        LOG.info(
            "SerialHistory method=%s uid=%s subjectHash=%s",
            request.method,
            uid,
            owner_id(actor["sub"]),
        )
        return web.Response(body=bytes(output), content_type="application/octet-stream")

    async def proxy(self, request, actor, claims, host, expires):
        serial = claims.get("kind") == "Serial"
        socket = web.WebSocketResponse(
            protocols=("binary",),
            heartbeat=15,
            max_msg_size=LIMIT if serial else 1 << 20,
            compress=False,
        )
        if not socket.can_prepare(request).ok:
            raise web.HTTPBadRequest()
        try:
            async with asyncio.timeout(4):
                reader, writer = await asyncio.open_connection(host, 5901 if serial else 5900)
        except (OSError, TimeoutError):
            raise web.HTTPServiceUnavailable() from None
        tasks = []
        try:
            if serial:
                await self.serial_command(
                    reader, writer, WRITE if claims["mode"] == "ReadWrite" else READ
                )
            # Opening the transport can take several seconds.
            async with asyncio.timeout(4):
                _, expires = await self.attach_route(actor, claims)
            if time.time() >= min(expires, actor["exp"], claims["exp"]):
                raise web.HTTPForbidden()
            await socket.prepare(request)
            if serial:
                LOG.info("SerialAttach uid=%s mode=%s", claims["uid"], claims["mode"])

            async def inbound():
                async for message in socket:
                    if message.type != WSMsgType.BINARY:
                        return
                    if serial and claims["mode"] == "ReadOnly":
                        continue
                    writer.write(message.data)
                    await writer.drain()

            async def outbound():
                while data := await reader.read(65536):
                    await socket.send_bytes(data)

            async def authorize():
                while time.time() < min(expires, actor["exp"]):
                    await asyncio.sleep(2)
                    async with asyncio.timeout(4):
                        await self.attach_route(actor, claims)

            tasks = [asyncio.create_task(part()) for part in (inbound, outbound, authorize)]
            async with asyncio.timeout_at(
                asyncio.get_running_loop().time() + max(0, min(expires, actor["exp"]) - time.time())
            ):
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (ConnectionError, TimeoutError):
            if not socket.prepared:
                raise web.HTTPServiceUnavailable() from None
        finally:
            if serial:
                writer.transport.abort()
            else:
                writer.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if socket.prepared:
                await socket.close()
            if serial:
                LOG.info("SerialDetach uid=%s", claims["uid"])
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
        app.router.add_get("/serial", handler.websocket)
        app.router.add_get("/serial/history/{name}", handler.history)
        app.router.add_delete("/serial/history/{name}", handler.history)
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
    handler.settings_path = Path("/etc/consolekit/gateway.json")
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
