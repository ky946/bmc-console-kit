# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Measure ConsoleKit serial on loopback with bounded, reproducible workloads."""

import asyncio
import json
import math
import resource
import socket
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from bmc_console_kit.runtime.main import Session
from bmc_console_kit.runtime.serial import CHUNK, OK, READ, WRITE
from tests.load import loopback_server

SAMPLES = 300
BURST_BYTES = 8 << 20
PARALLEL_SESSIONS = 8
PATTERN = bytes(range(256)) * (CHUNK // 256)
BURST = tuple(index.to_bytes(4, "big") + PATTERN[4:] for index in range(BURST_BYTES // CHUNK))


@asynccontextmanager
async def viewer(port, verb, *, slow=False):
    reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=4096 if slow else CHUNK)
    if slow:
        sock = writer.get_extra_info("socket")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    try:
        writer.write(verb)
        await writer.drain()
        assert await reader.readexactly(len(OK)) == OK
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


async def exercise(slow):
    upstream = asyncio.Queue()

    async def echo(reader, writer):
        upstream.put_nowait(writer)
        try:
            while block := await reader.read(CHUNK):
                writer.write(block)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with loopback_server(echo) as host_port:
        session = Session(
            {
                "consoleType": "Serial",
                "transport": "serial-gateway-v1",
                "backend": "serial-tcp",
                "accessMode": "ReadWrite",
                "historySeconds": 30,
                "endpoint": {
                    "address": "127.0.0.1",
                    "port": host_port,
                    "path": "/",
                    "server_name": None,
                },
                "expiresAt": (datetime.now(UTC) + timedelta(seconds=45)).isoformat(),
            },
            {},
        )
        async with (
            await session.listen("127.0.0.1", 0) as listener,
            asyncio.timeout(30),
        ):
            port = listener.sockets[0].getsockname()[1]
            latencies = []

            async def measure(reader, writer, host):
                for index in range(SAMPLES):
                    request = index.to_bytes(4, "big")
                    start = time.perf_counter_ns()
                    writer.write(request)
                    await writer.drain()
                    assert await reader.readexactly(4) == request
                    latencies.append((time.perf_counter_ns() - start) / 1e6)

                async def burst():
                    for block in BURST:
                        host.write(block)
                        await host.drain()

                async def receive_burst():
                    for block in BURST:
                        assert await reader.readexactly(CHUNK) == block

                start = time.perf_counter()
                await asyncio.gather(burst(), receive_burst())
                return time.perf_counter() - start

            try:
                async with viewer(port, WRITE) as (reader, writer):
                    host = await upstream.get()
                    if slow:
                        active_writer = session.serial.writer
                        async with viewer(port, READ, slow=True):
                            burst_seconds = await measure(reader, writer, host)
                            while len(session.serial.peers) != 1:
                                await asyncio.sleep(0.005)
                            assert session.serial.writer is active_writer
                            writer.write(b"after burst")
                            await writer.drain()
                            assert await reader.readexactly(11) == b"after burst"
                    else:
                        burst_seconds = await measure(reader, writer, host)
                await session.idle.wait()
                reconnect_start = time.perf_counter()
                async with viewer(port, WRITE) as (reader, writer):
                    writer.write(b"reopen")
                    await writer.drain()
                    assert await reader.readexactly(6) == b"reopen"
                await session.idle.wait()
                reconnect_ms = (time.perf_counter() - reconnect_start) * 1000
            finally:
                await session.stop_connections()
                assert session.safe_to_attach
    return latencies, burst_seconds, reconnect_ms


async def run_case(count, slow):
    results = await asyncio.gather(*(exercise(slow) for _ in range(count)))
    timings = sorted(latency for latencies, _, _ in results for latency in latencies)

    def percentile(fraction):
        return round(timings[math.ceil(len(timings) * fraction) - 1], 3)

    throughput = [BURST_BYTES / (1 << 20) / elapsed for _, elapsed, _ in results]
    return {
        "sessions": count,
        "slow_observers_evicted": count if slow else 0,
        "echo_samples": len(timings),
        "echo_milliseconds": {
            "p50": percentile(0.50),
            "p95": percentile(0.95),
            "p99": percentile(0.99),
        },
        "minimum_session_burst_mib_per_second": round(min(throughput), 1),
        "total_payload_mib": count * BURST_BYTES // (1 << 20),
        "maximum_reconnect_and_cleanup_ms": round(max(reconnect for _, _, reconnect in results), 2),
    }


async def main():
    cpu_start = time.process_time()
    baseline = await run_case(1, False)
    parallel = await run_case(PARALLEL_SESSIONS, True)
    print(
        json.dumps(
            {
                "single_writer": baseline,
                "parallel_writers_with_slow_observers": parallel,
                "process_cpu_seconds": round(time.process_time() - cpu_start, 3),
                "process_peak_rss_mib": round(
                    resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
                ),
            }
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
