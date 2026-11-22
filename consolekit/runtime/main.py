"""Per-session runtime with an independent deadline and serial browser ownership."""

import asyncio
import hmac
import json
import logging
import signal
from datetime import UTC, datetime
from pathlib import Path

from aiohttp import web

from consolekit.core.backend import Endpoint, UncertainOpen, backend_factory
from consolekit.runtime.rfb import VERSION, HeldInput, RFBError, ServerStream, negotiate, send_input

LOG = logging.getLogger("consolekit.runtime")


class Session:
    def __init__(self, config: dict, credentials: dict[str, str]):
        self.backend = backend_factory(config["backend"])(
            Endpoint(**config["endpoint"]), credentials
        )
        self.deadline = datetime.fromisoformat(config["expiresAt"])
        self.stop_token = config.get("stopToken")
        self.read_only = config["accessMode"] == "ReadOnly"
        self.key_interval = config.get("keyIntervalMs", 0) / 1000
        if not 0 <= self.key_interval <= 1:
            raise ValueError("unsupported key interval")
        self.attached = False
        self.safe_to_attach = True
        self.active: set[asyncio.Task] = set()
        self.draining: set[asyncio.Task] = set()
        self.idle = asyncio.Event()
        self.idle.set()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.attached or not self.safe_to_attach or datetime.now(UTC) >= self.deadline:
            writer.close()
            return
        task = asyncio.current_task()
        self.attached = True
        self.idle.clear()
        self.active.add(task)
        connection = None
        opening = False
        held = HeldInput()
        pumps = []
        try:
            async with asyncio.timeout(12):
                # TCP readiness probes must not allocate a remote KVM session.
                writer.write(VERSION)
                await writer.drain()
                if await reader.readexactly(12) != VERSION:
                    raise RFBError("client RFB version")
                opening = True
                connection = await self.backend.open()
                source = ServerStream(connection)
                await negotiate(source, reader, writer)
            pumps = [
                asyncio.create_task(source.pump(writer)),
                asyncio.create_task(
                    send_input(reader, connection, held, self.read_only, self.key_interval)
                ),
            ]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except UncertainOpen:
            self.safe_to_attach = False
            LOG.warning("UpstreamOpenUncertain")
        except (EOFError, ConnectionResetError, BrokenPipeError):
            pass
        except asyncio.CancelledError:
            if connection is None and opening:
                self.safe_to_attach = False
            raise
        except Exception:  # noqa: BLE001
            LOG.warning("ConsoleTransportFailed")
        finally:
            self.draining.add(task)
            try:
                writer.close()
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
            LOG.warning("UpstreamCloseUnconfirmed")

    async def start_management(self, shutdown: asyncio.Event) -> web.AppRunner:
        async def stop(request):
            supplied = request.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied, f"Bearer {self.stop_token}"):
                raise web.HTTPForbidden()
            shutdown.set()
            return web.Response(status=202)

        app = web.Application(client_max_size=1024)
        app.router.add_post("/stop", stop)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8090).start()
        return runner

    async def serve(self, port: int) -> bool:
        shutdown = asyncio.Event()
        for name in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(name, shutdown.set)
        remaining = (self.deadline - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return True
        server = await asyncio.start_server(self.handle, "0.0.0.0", port)
        management = await self.start_management(shutdown) if self.stop_token else None
        try:
            async with server:
                try:
                    await asyncio.wait_for(shutdown.wait(), timeout=remaining)
                except TimeoutError:
                    pass
                server.close()
                await self.stop_connections()
        finally:
            server.close()
            if management:
                await management.cleanup()
        return self.safe_to_attach


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="/etc/consolekit/runtime.json")
    parser.add_argument("--credentials", default="/var/run/consolekit/credentials")
    parser.add_argument("--port", type=int, default=5900)
    parser.add_argument("--termination-log", default="/dev/termination-log")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    confirmed = False
    try:
        credentials = {}
        for key in ("username", "password", "ca.crt"):
            path = Path(args.credentials) / key
            if path.is_file():
                credentials[key] = path.read_text()
        session = Session(json.loads(Path(args.config).read_text()), credentials)
        confirmed = asyncio.run(session.serve(args.port))
    except Exception:  # noqa: BLE001
        LOG.error("RuntimeConfigurationOrTransportFailed")
    Path(args.termination_log).write_text("cleanup-confirmed" if confirmed else "cleanup-uncertain")
    raise SystemExit(0 if confirmed else 1)
