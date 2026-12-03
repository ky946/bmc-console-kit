# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Start the fixture runtime with a new absolute lifetime for each test run."""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from bmc_console_kit.runtime.main import main

settings = {
    "backend": "rfb-fixture",
    "endpoint": {
        "address": os.environ.get("FIXTURE_HOST", "fixture"),
        "port": 5900,
        "path": "/",
        "server_name": None,
    },
    "accessMode": "ReadWrite",
    "expiresAt": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
}
config = Path("/tmp/runtime.json")
config.write_text(json.dumps(settings))
sys.argv = [
    "consolekit-runtime",
    "--config",
    str(config),
    "--termination-log",
    "/tmp/termination-log",
]
main()
