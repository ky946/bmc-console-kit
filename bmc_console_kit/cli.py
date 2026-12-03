# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""ConsoleKit command line for inventory operations and Kubernetes recovery."""

import argparse
import asyncio
import json
import ssl
import sys
from pathlib import Path

from bmc_console_kit.client import ConsoleAPIError, ConsoleClient
from bmc_console_kit.runtime.diagnostics import RuntimeFailure
from bmc_console_kit.runtime.main import load_session
from bmc_console_kit.runtime.probe import probe


def inventory(args):
    if bool(args.client_cert) != bool(args.client_key):
        raise ValueError("provide both a client certificate and its key")
    tls = ssl.create_default_context(cafile=args.ca)
    if args.client_cert:
        tls.load_cert_chain(args.client_cert, args.client_key)
    identity = args.identity_file.read_text().strip()
    with ConsoleClient(args.origin, identity, tls=tls) as client:
        if args.command == "attach":
            from bmc_console_kit.terminal import attach

            asyncio.run(attach(args.origin, identity, tls, client.ticket(args.name)))
            return {"detached": True}
        if args.command == "open":
            return client.open(
                args.target,
                args.idempotency_key,
                access=args.access,
                duration=args.duration,
                console_type=args.console_type,
            )
        if args.command == "status":
            return client.status(args.name)
        if args.command == "ticket":
            return client.ticket(args.name)
        if args.command == "close":
            return client.request_close(args.name)
        return client.wait(args.name, args.phase, timeout=args.timeout)


def cluster(args):
    try:
        from kubernetes import config
        from kubernetes.client.exceptions import ApiException
    except ImportError:
        raise RuntimeError("install the ConsoleKit kubernetes extra for this command") from None
    from bmc_console_kit.core.kube import Sessions
    from bmc_console_kit.recovery import RecoveryError, diagnose, recover

    try:
        with config.new_client_from_config(
            config_file=args.kubeconfig, context=args.context
        ) as api:
            sessions = Sessions(args.namespace, api)
            if args.command == "diagnose":
                return diagnose(sessions, args.name)
            return recover(sessions, args.name, args.uid, args.evidence, apply=args.apply)
    except ApiException as error:
        raise RuntimeError(f"Kubernetes request failed with HTTP {error.status}") from None
    except config.ConfigException:
        raise RuntimeError("Kubernetes configuration unavailable") from None
    except RecoveryError as error:
        raise RuntimeError(str(error)) from None


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    http = argparse.ArgumentParser(add_help=False)
    http.add_argument("--origin", required=True)
    http.add_argument("--identity-file", required=True, type=Path)
    http.add_argument("--ca")
    http.add_argument("--client-cert")
    http.add_argument("--client-key")
    opening = commands.add_parser("open", parents=[http])
    opening.add_argument("target")
    opening.add_argument("--idempotency-key", required=True)
    opening.add_argument("--access", choices=("ReadOnly", "ReadWrite"), default="ReadOnly")
    opening.add_argument("--duration", type=int)
    opening.add_argument("--console-type", choices=("Graphical", "Serial"), default="Graphical")
    for name in ("status", "ticket", "close", "wait", "attach"):
        command = commands.add_parser(name, parents=[http])
        command.add_argument("name")
        if name == "wait":
            command.add_argument("phase", choices=("Ready", "Closed"))
            command.add_argument("--timeout", type=float, default=30)

    preflight = commands.add_parser("preflight")
    preflight.add_argument("--config", type=Path, required=True)
    preflight.add_argument("--credentials", type=Path, required=True)
    preflight.add_argument("--probe", action="store_true")

    kube = argparse.ArgumentParser(add_help=False)
    kube.add_argument("--kubeconfig", required=True)
    kube.add_argument("--context", required=True)
    kube.add_argument("--namespace", required=True)
    commands.add_parser("diagnose", parents=[kube]).add_argument("name")
    recovery = commands.add_parser("recover", parents=[kube])
    recovery.add_argument("name")
    recovery.add_argument("--uid", required=True)
    recovery.add_argument("--evidence", required=True)
    recovery.add_argument(
        "--apply",
        action="store_true",
        help="attest that the old runtime and BMC console session are confirmed stopped",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            session = load_session(args.config, args.credentials)
            result = (
                asyncio.run(probe(session))
                if args.probe
                else {"ok": True, "reason": "ConfigurationValid"}
            )
        elif args.command in ("diagnose", "recover"):
            result = cluster(args)
        else:
            result = inventory(args)
    except RuntimeFailure as error:
        result = {"ok": False, "reason": error.reason}
    except (ConsoleAPIError, RuntimeError, TimeoutError) as error:
        parser.exit(1, f"consolekit: {error}\n")
    except (OSError, ValueError):
        parser.exit(1, "consolekit: invalid or unavailable configuration\n")
    output = sys.stderr if args.command == "attach" and not sys.stdout.isatty() else sys.stdout
    print(json.dumps(result), file=output)
    if result.get("ok") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
