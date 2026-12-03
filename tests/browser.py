# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Stock noVNC picture, controlled keyboard and reconnect checks."""

import argparse
import asyncio
import os
import time
import uuid
from pathlib import Path

import httpx
from playwright.async_api import async_playwright

from bmc_console_kit.gateway.auth import IDENTITY_AUDIENCE, issue

FRAME = """() => {
  const canvas = document.querySelector('canvas');
  if (!canvas || canvas.width !== 128 || canvas.height !== 40) return false;
  const data = canvas.getContext('2d').getImageData(0, 0, 1, 1).data;
  return data[0] === 52 && data[1] === 34 && data[2] === 18;
}"""


async def ready(api, name):
    for _ in range(40):
        reply = await api.get(f"/v1/sessions/{name}")
        reply.raise_for_status()
        if reply.json()["phase"] == "Ready":
            return
        await asyncio.sleep(0.5)
    raise RuntimeError("session did not reach listener readiness")


async def run(args):
    token = None
    if args.identity_key:
        token = issue(
            args.identity_key.read_bytes(),
            {
                "aud": IDENTITY_AUDIENCE,
                "sub": args.subject,
                "exp": int(time.time()) + 180,
            },
        )

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with (
        httpx.AsyncClient(
            base_url=args.origin,
            headers=headers,
            verify=not args.fixture_tls,
            timeout=5,
            trust_env=False,
        ) as api,
        httpx.AsyncClient(timeout=5, trust_env=False) as observer,
        async_playwright() as pw,
    ):
        text = await observer.get(args.observe)
        if text.text != "":
            raise RuntimeError("restart the disposable fixture before running this check")
        browser = await pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"))
        context = await browser.new_context(ignore_https_errors=args.fixture_tls)
        name = None
        try:
            if token:
                await context.add_cookies(
                    [
                        {
                            "name": "__Host-consolekit",
                            "value": token,
                            "url": args.origin,
                            "httpOnly": True,
                            "secure": True,
                            "sameSite": "Strict",
                        }
                    ]
                )
                response = await api.post(
                    "/v1/sessions",
                    json={
                        "target": args.target,
                        "accessMode": "ReadWrite",
                        "durationSeconds": 120,
                    },
                    headers={"Idempotency-Key": uuid.uuid4().hex},
                )
                response.raise_for_status()
                name = response.json()["name"]
                await ready(api, name)
                response = await api.post(f"/v1/sessions/{name}/ticket")
                response.raise_for_status()
                viewer = args.origin + response.json()["viewerURL"]
            else:
                viewer = args.origin + "/vnc.html?autoconnect=1&path=websockify"

            page = await context.new_page()
            await page.goto(viewer, wait_until="domcontentloaded")
            await page.wait_for_function(FRAME, timeout=10000)
            await page.locator("canvas").click()
            await page.keyboard.type("KIT42", delay=100)
            for _ in range(20):
                if (await observer.get(args.observe)).text == "KIT42":
                    break
                await asyncio.sleep(0.25)
            else:
                raise RuntimeError("keyboard input did not reach the fixture")

            await page.close()
            await asyncio.sleep(1)
            page = await context.new_page()
            await page.goto(viewer, wait_until="domcontentloaded")
            await page.wait_for_function(FRAME, timeout=10000)
            if (await observer.get(args.observe)).text != "KIT42":
                raise RuntimeError("reconnect duplicated input")
            print("PASS stock noVNC picture, KIT42 exactly once, reconnect")
        finally:
            await context.close()
            await browser.close()
            if name:
                result = await api.delete(f"/v1/sessions/{name}")
                result.raise_for_status()
                for _ in range(30):
                    result = await api.get(f"/v1/sessions/{name}")
                    result.raise_for_status()
                    if result.json()["phase"] == "Closed":
                        print("PASS Kubernetes session cleanup")
                        break
                    await asyncio.sleep(0.5)
                else:
                    raise RuntimeError("Kubernetes cleanup was not confirmed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", default="http://127.0.0.1:16080")
    parser.add_argument("--observe", default="http://127.0.0.1:18080/text")
    parser.add_argument("--identity-key", type=Path)
    parser.add_argument("--subject", default="fixture-operator")
    parser.add_argument("--target", default="fixture")
    parser.add_argument("--fixture-tls", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
