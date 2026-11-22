import asyncio
from datetime import UTC, datetime, timedelta

from consolekit.runtime.main import Session


async def test_stop_waits_for_upstream_cleanup_already_in_progress():
    session = Session(
        {
            "backend": "rfb-fixture",
            "endpoint": {"address": "127.0.0.1", "port": 5900, "path": "/rfb", "server_name": None},
            "accessMode": "ReadWrite",
            "expiresAt": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
        },
        {},
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def draining():
        task = asyncio.current_task()
        session.active.add(task)
        session.draining.add(task)
        started.set()
        await release.wait()

    current = asyncio.create_task(draining())
    await started.wait()
    shutdown = asyncio.create_task(session.stop_connections())
    await asyncio.sleep(0)
    assert not current.cancelled()
    assert not shutdown.done()
    release.set()
    await shutdown
    assert current.done()
    assert not current.cancelled()
