# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from bmc_console_kit.backends.sol import IPMISOL, SOLConnection
from bmc_console_kit.core.backend import Endpoint, UncertainOpen
from bmc_console_kit.runtime.diagnostics import RuntimeFailure


@pytest.mark.parametrize(
    ("path", "cipher"), [("/", "17"), ("/cipher/17", "17"), ("/cipher/3", "3")]
)
async def test_sol_open_and_send_preserve_line_initial_escapes(path, cipher, monkeypatch):
    adapter = IPMISOL(
        Endpoint("192.0.2.7", 623, path, None), {"username": "operator", "password": "fixture"}
    )
    reader = asyncio.StreamReader()
    reader.feed_data(b"[SOL Session operational.  Use ~? for help]\nhost\x00")
    reader.feed_eof()
    stderr = asyncio.StreamReader()
    stderr.feed_data(b"tcgetattr: test\nalready de-activated\n")
    stderr.feed_eof()
    child = Mock(
        stdout=reader, stderr=stderr, stdin=Mock(drain=AsyncMock()), returncode=0, wait=AsyncMock()
    )
    start = AsyncMock(return_value=child)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    stream = await adapter.open()
    args = start.await_args.args
    assert args[args.index("-C") + 1] == cipher
    assert "fixture" not in args and start.await_args.kwargs["env"]["IPMI_PASSWORD"] == "fixture"
    assert await stream.read() == b"host\x00"
    for fragment in (b"~first\r", b"~next\n", b"~last~\xff"):
        await stream.send(fragment)
    assert (
        b"".join(call.args[0] for call in child.stdin.write.call_args_list)
        == b"~~first\r~~next\n~~last~\xff"
    )
    assert await stream.close()


@pytest.mark.parametrize(
    ("message", "error"),
    [
        (b"already active on another session", "SerialChannelBusy"),
        (b"RAKP 2 HMAC is invalid", "BMCAuthenticationFailed"),
        (b"unexpected helper exit", None),
    ],
)
async def test_sol_open_failure_classification_and_child_cleanup(message, error, monkeypatch):
    stdout = asyncio.StreamReader()
    stdout.feed_eof()
    stderr = asyncio.StreamReader()
    stderr.feed_data(message + b"\n")
    stderr.feed_eof()
    child = Mock(stdout=stdout, stderr=stderr, returncode=1, wait=AsyncMock())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    adapter = IPMISOL(
        Endpoint("192.0.2.7", 623, "/", None), {"username": "operator", "password": "fixture"}
    )
    with pytest.raises(RuntimeFailure if error else UncertainOpen, match=error):
        await adapter.open()
    child.stdin.close.assert_called_once()
    child.wait.assert_awaited_once()


async def test_sol_close_drains_a_full_pipe_without_exposing_uart_data():
    # A noisy UART can fill stdout after the viewer's output pump has stopped.
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        "import sys; sys.stdout.buffer.write(b'x' * (2 << 20)); sys.stdin.buffer.read()",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    transport = SOLConnection(child)
    async with asyncio.timeout(3):
        assert await child.stdout.readexactly(1) == b"x"
        assert await transport.close()
    assert child.returncode == 0


async def test_sol_deactivation_diagnostic_overrides_successful_process_exit():
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; sys.stdin.read(); print('Error de-activating SOL payload', file=sys.stderr)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(3):
        assert not await SOLConnection(child).close()
    assert child.returncode == 0
