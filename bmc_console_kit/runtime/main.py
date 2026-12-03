# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Per-session runtime with an independent deadline and serial browser ownership."""

import asyncio
import hmac
import json
import logging
import signal
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from aiohttp import web

from bmc_console_kit.core.backend import Endpoint, UncertainOpen, backend_factory
from bmc_console_kit.runtime.diagnostics import RuntimeFailure, backend_failure
from bmc_console_kit.runtime.rfb import (
    VERSION,
    HeldInput,
    RFBError,
    ServerStream,
    negotiate,
    send_input,
)
from bmc_console_kit.runtime.serial import SerialHub

LOG = logging.getLogger("bmc_console_kit.runtime")
MAX_PENDING_INPUT = 128 * 1024


class ViewerReader(asyncio.StreamReader):
    """Signal peer EOF immediately, including when decoded input is still buffered."""

    def __init__(self):
        super().__init__(limit=MAX_PENDING_INPUT)
        self.disconnected = asyncio.Event()
        self.pending_bytes = 0

    def feed_data(self, data: bytes) -> None:
        if self.disconnected.is_set():
            return
        if self.pending_bytes + len(data) > MAX_PENDING_INPUT:
            # Closing at the cap keeps transport reads from pausing before EOF,
            # which could otherwise hide the disconnect behind paced input.
            self.set_exception(RuntimeFailure("ViewerInputQueueFull"))
            return
        self.pending_bytes += len(data)
        super().feed_data(data)

    async def readexactly(self, size: int) -> bytes:
        data = await super().readexactly(size)
        self.pending_bytes -= len(data)
        return data

    async def read(self, size=-1):
        data = await super().read(size)
        self.pending_bytes -= len(data)
        return data

    def feed_eof(self):
        super().feed_eof()
        self.disconnected.set()

    def set_exception(self, error):
        super().set_exception(error)
        self.disconnected.set()


class Session:
    def __init__(self, config: dict, credentials: dict[str, str]):
        self.console_type = config.get("consoleType", "Graphical")
        if self.console_type not in ("Graphical", "Serial"):
            raise RuntimeFailure("RuntimeConfigurationInvalid")
        serial = self.console_type == "Serial"
        transports = ("serial-gateway-v1", "serial-raw") if serial else ("rfb-3.8-none",)
        transport = config.get("transport", transports[0])
        history = config.get("historySeconds", 0)
        if (
            transport not in transports
            or type(history) is not int
            or not 0 <= history <= 3600
            or (history and transport != "serial-gateway-v1")
        ):
            raise RuntimeFailure("RuntimeConfigurationInvalid")
        self.stage = "ListenerReady"
        self.serial = SerialHub(self, transport, history) if serial else None
        self.endpoint = Endpoint(**config["endpoint"])
        if (
            not isinstance(self.endpoint.address, str)
            or not self.endpoint.address
            or type(self.endpoint.port) is not int
            or not 1 <= self.endpoint.port <= 65535
            or not isinstance(self.endpoint.path, str)
            or not self.endpoint.path.startswith("/")
        ):
            raise RuntimeFailure("RuntimeConfigurationInvalid")
        self.deadline = datetime.fromisoformat(config["expiresAt"])
        if self.deadline.utcoffset() is None:
            raise RuntimeFailure("RuntimeConfigurationInvalid")
        self.stop_token = config.get("stopToken")
        if config["accessMode"] not in ("ReadOnly", "ReadWrite"):
            raise RuntimeFailure("RuntimeConfigurationInvalid")
        self.read_only = config["accessMode"] == "ReadOnly"
        interval = config.get("keyIntervalMs", 0)
        if type(interval) is not int or not 0 <= interval <= 1000:
            raise RuntimeFailure("RuntimeConfigurationInvalid")
        self.key_interval = interval / 1000
        backend = config["backend"]
        if not isinstance(backend, str) or not backend:
            raise RuntimeFailure("RuntimeConfigurationInvalid")
        try:
            factory = (
                backend_factory(backend, serial=True) if self.serial else backend_factory(backend)
            )
        except Exception as error:
            raise RuntimeFailure("BackendUnavailable") from error
        try:
            self.backend = factory(self.endpoint, credentials)
        except Exception as error:
            reason = backend_failure(error)
            if reason == "BackendOpenFailed":
                reason = "RuntimeConfigurationInvalid"
            raise RuntimeFailure(reason) from error
        self.attached = False
        self.safe_to_attach = True
        self.diagnostic: str | None = None
        self.active: set[asyncio.Task] = set()
        self.draining: set[asyncio.Task] = set()
        self.idle = asyncio.Event()
        self.idle.set()

    def report(self, reason: str) -> None:
        self.diagnostic = reason
        LOG.warning("ConsoleRuntime reason=%s", reason)

    async def listen(self, host: str, port: int, *, preflight=False) -> asyncio.Server:
        handle = partial(self.serial.handle if self.serial else self.handle, preflight=preflight)

        def protocol():
            return asyncio.StreamReaderProtocol(ViewerReader(), handle)

        return await asyncio.get_running_loop().create_server(protocol, host, port)

    async def handle(
        self, reader: ViewerReader, writer: asyncio.StreamWriter, *, preflight=False
    ) -> None:
        if self.attached or not self.safe_to_attach or datetime.now(UTC) >= self.deadline:
            writer.close()
            return
        task = asyncio.current_task()
        self.attached = True
        self.diagnostic = None
        self.idle.clear()
        self.active.add(task)
        connection = None
        held = HeldInput()
        pumps: list[asyncio.Task] = []

        async def attach():
            nonlocal connection
            async with asyncio.timeout(12):
                # TCP readiness probes must not allocate a remote KVM session.
                writer.write(VERSION)
                await writer.drain()
                if await reader.readexactly(12) != VERSION:
                    raise RuntimeFailure("ViewerHandshakeFailed")
                if reader.disconnected.is_set():
                    return
                try:
                    connection = await self.backend.open()
                except (asyncio.CancelledError, UncertainOpen):
                    self.safe_to_attach = False
                    raise
                except Exception as error:
                    raise RuntimeFailure(backend_failure(error)) from error
                source = ServerStream(connection)
                try:
                    await negotiate(source, reader, writer)
                except (EOFError, RFBError) as error:
                    if reader.disconnected.is_set():
                        return
                    raise RuntimeFailure("KVMHandshakeFailed") from error

            pumps.append(asyncio.create_task(source.pump(writer)))
            pumps.append(
                asyncio.create_task(
                    send_input(
                        reader,
                        connection,
                        held,
                        self.read_only or preflight,
                        self.key_interval,
                        reader.disconnected,
                    )
                )
            )
            done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for pump in done:
                pump.result()

        attached = asyncio.create_task(attach())
        disconnected = asyncio.create_task(reader.disconnected.wait())
        try:
            done, _ = await asyncio.wait(
                (attached, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if attached in done:
                attached.result()
            elif isinstance(error := reader.exception(), RuntimeFailure):
                self.report(error.reason)
        except RuntimeFailure as error:
            self.report(error.reason)
        except UncertainOpen as error:
            self.report(backend_failure(error))
        except (EOFError, ConnectionResetError, BrokenPipeError):
            pass
        except TimeoutError:
            self.report("ConsoleHandshakeTimeout")
        except Exception:  # noqa: BLE001
            self.report("ConsoleTransportFailed")
        finally:
            self.draining.add(task)
            try:
                reader.disconnected.set()
                writer.close()
                attached.cancel()
                disconnected.cancel()
                await asyncio.gather(attached, disconnected, return_exceptions=True)
                for pump in pumps:
                    pump.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
                if connection:
                    await self.close_connection(connection, held)
            except asyncio.CancelledError:
                self.safe_to_attach = False
                raise
            finally:
                writer.close()
                self.draining.discard(task)
                self.active.discard(task)
                self.attached = False
                self.idle.set()

    async def stop_connections(self) -> None:
        active = tuple(self.active)
        for task in active:
            if task not in self.draining:
                task.cancel()
        await asyncio.gather(*active, return_exceptions=True)

    async def close_connection(self, connection, held: HeldInput) -> None:
        reset = True
        try:
            async with asyncio.timeout(2):
                await held.release(connection)
        except Exception:  # noqa: BLE001
            reset = False
        try:
            async with asyncio.timeout(8):
                closed = await connection.close()
        except Exception:  # noqa: BLE001
            closed = False
        if not reset or not closed:
            self.safe_to_attach = False
            self.report("UpstreamCloseUnconfirmed")

    async def start_management(self, shutdown: asyncio.Event) -> web.AppRunner:
        async def stop(request):
            supplied = request.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied, f"Bearer {self.stop_token}"):
                raise web.HTTPForbidden()
            shutdown.set()
            return web.Response(status=202)

        app = web.Application(client_max_size=1024)

        async def readiness(request):
            return web.json_response(
                {"stage": self.stage, "reason": self.diagnostic},
                status=200 if self.safe_to_attach else 503,
            )

        app.router.add_get("/readyz", readiness)
        app.router.add_post("/stop", stop)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8090).start()
        return runner

    async def serve(self, port: int) -> bool:
        shutdown = asyncio.Event()
        for name in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(name, shutdown.set)
        if self.deadline <= datetime.now(UTC):
            return True
        management = await self.start_management(shutdown) if self.stop_token else None
        server = None
        try:
            server = await self.listen("0.0.0.0", port)
            remaining = (self.deadline - datetime.now(UTC)).total_seconds()
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=remaining)
            except TimeoutError:
                pass
        finally:
            if server:
                server.close()
                await self.stop_connections()
                await server.wait_closed()
            if self.serial:
                self.serial.history.clear()
            if management:
                await management.cleanup()
        return self.safe_to_attach


def load_session(config_path: Path, credentials_dir: Path) -> Session:
    try:
        credentials = {
            name: path.read_text()
            for name in ("username", "password", "ca.crt", "ssh-key", "known_hosts")
            if (path := credentials_dir / name).is_file()
        }
        return Session(json.loads(config_path.read_text()), credentials)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeFailure("RuntimeConfigurationInvalid") from error


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="/etc/consolekit/runtime.json")
    parser.add_argument("--credentials", default="/var/run/consolekit/credentials")
    parser.add_argument("--port", type=int, default=5900)
    parser.add_argument("--termination-log", default="/dev/termination-log")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        session = load_session(Path(args.config), Path(args.credentials))
    except RuntimeFailure as error:
        LOG.error("ConsoleRuntime reason=%s", error.reason)
        Path(args.termination_log).write_text("startup-failed:" + error.reason)
        raise SystemExit(2) from None
    try:
        confirmed = asyncio.run(session.serve(args.port))
    except Exception:  # noqa: BLE001
        confirmed = False
        LOG.error("ConsoleRuntime reason=RuntimeServeFailed")
    Path(args.termination_log).write_text("cleanup-confirmed" if confirmed else "cleanup-uncertain")
    raise SystemExit(0 if confirmed else 1)
