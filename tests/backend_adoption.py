# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Build and exercise the independent example backend from installed wheels."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def main():
    repo = Path(__file__).resolve().parents[1]
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    with tempfile.TemporaryDirectory(prefix="consolekit-backend-") as directory:
        work = Path(directory)
        wheels = work / "wheels"
        for source in (repo, repo / "docs/examples/backend"):
            subprocess.run(
                ["uv", "build", "--wheel", "--out-dir", str(wheels)],
                cwd=source,
                env=env,
                check=True,
            )
        subprocess.run(["uv", "venv", "--python", "3.12", "runtime"], cwd=work, env=env, check=True)
        python = str(work / "runtime/bin/python")
        core = next(wheels.glob("bmc_console_kit-*.whl"))
        backend = next(wheels.glob("example_transport-*.whl"))
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                python,
                f"{core}[kubernetes]",
                str(backend),
            ],
            cwd=work,
            env=env,
            check=True,
        )
        subprocess.run(["uv", "pip", "check", "--python", python], cwd=work, env=env, check=True)
        subprocess.run(
            [str(work / "runtime/bin/consolekit-ctl"), "--help"],
            cwd=work,
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        for relative in (
            "__init__.py",
            "load.py",
            "serial_recovery.py",
            "fixtures/serial-boot.S",
            "fixtures/rfb_server.py",
            "firmware/__init__.py",
            "firmware/run.py",
        ):
            target = work / "tests" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo / "tests" / relative, target)
        subprocess.run(
            [python, "-m", "tests.load", "--backend", "example-loopback", "--runtime-only"],
            cwd=work,
            env=env,
            check=True,
            timeout=50,
        )

        subprocess.run(
            [python, "-m", "tests.serial_recovery", "--backend", "example-serial"],
            cwd=work,
            env=env,
            check=True,
            timeout=40,
        )


if __name__ == "__main__":
    main()
