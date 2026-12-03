# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""The in-image BMC transport plugin interface."""

from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import Protocol


@dataclass(frozen=True)
class Endpoint:
    address: str
    port: int
    path: str
    server_name: str | None


class Connection(Protocol):
    async def read(self) -> bytes: ...

    async def send(self, data: bytes) -> None: ...

    async def close(self) -> bool:
        """Report whether the upstream closed with the backend's expected evidence."""
        ...


class Backend(Protocol):
    def __init__(self, endpoint: Endpoint, credentials: dict[str, str]) -> None: ...

    async def open(self) -> Connection: ...


def backend_factory(name: str, *, serial: bool = False) -> type[Backend]:
    plugins = entry_points(
        group="consolekit.serial.v1" if serial else "consolekit.backends.v1", name=name
    )
    if len(plugins) != 1:
        raise ValueError("missing or ambiguous transport plugin")
    return next(iter(plugins)).load()


class UncertainOpen(Exception):
    """The upstream may have allocated a connection or session before returning an error."""
