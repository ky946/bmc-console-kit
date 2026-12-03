# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Exercise both installed viewer paths with an existing emulated portal login."""

import argparse
import asyncio
import ssl
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession

from bmc_console_kit.client import https_origin


async def exercise(args):
    api_origin, viewer_origin = https_origin(args.api), https_origin(args.viewer)
    origin = https_origin(args.origin)
    tls = ssl.create_default_context(cafile=args.ca)
    tls.load_cert_chain(args.cert, args.key)
    # The site has already authenticated the user and minted its gateway credential.
    headers = {
        "Cookie": "__Host-consolekit=" + args.identity.read_text().strip(),
        "Origin": origin,
    }
    async with ClientSession(headers=headers) as portal:

        async def api(method, path, **kw):
            async with portal.request(
                method, api_origin + path, ssl=tls, allow_redirects=False, **kw
            ) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError(f"site request failed with HTTP {response.status}")
                return await response.json()

        async def wait(path, phase):
            async with asyncio.timeout(90):
                while (await api("GET", path))["phase"] != phase:
                    await asyncio.sleep(0.5)

        for kind, target in (("Graphical", args.graphical), ("Serial", args.serial)):
            session = await api(
                "POST",
                "/v1/sessions",
                headers={"Idempotency-Key": str(uuid.uuid4())},
                json={
                    "consoleType": kind,
                    "target": target,
                    "accessMode": "ReadOnly",
                    "durationSeconds": 90,
                },
            )
            path = "/v1/sessions/" + session["name"]
            try:
                await wait(path, "Ready")
                for _ in range(2):
                    ticket = await api("POST", path + "/ticket")
                    if kind == "Graphical":
                        asset = ticket["viewerURL"]
                        async with portal.get(
                            viewer_origin + asset, ssl=tls, allow_redirects=False
                        ) as response:
                            if response.status != 200:
                                raise RuntimeError("stock viewer unavailable")
                        stream = "/" + parse_qs(urlsplit(asset).query)["path"][0]
                    else:
                        stream = ticket["websocketPath"]
                    async with portal.ws_connect(
                        viewer_origin + stream, ssl=tls, protocols=["binary"]
                    ) as ws:
                        data = await asyncio.wait_for(ws.receive_bytes(), 6)
                        marker = b"RFB 003.008" if kind == "Graphical" else b"UART ready"
                        if marker not in data:
                            raise RuntimeError("unexpected fixture output")
                    await asyncio.sleep(0.5)
                print(
                    f"PASS {kind} enable, attach and fresh ticket reconnect with the original portal cookie",
                    flush=True,
                )
            finally:
                await api("DELETE", path)
                await wait(path, "Closed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("api", "viewer", "origin", "serial", "graphical"):
        parser.add_argument("--" + arg, required=True)
    for arg in ("ca", "cert", "key", "identity"):
        parser.add_argument("--" + arg, type=Path, required=True)
    asyncio.run(exercise(parser.parse_args()))


if __name__ == "__main__":
    main()
