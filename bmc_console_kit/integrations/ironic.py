# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Ironic container provider backed by ConsoleSession."""

import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from ironic.common.exception import ConsoleContainerError
from ironic.conf import CONF
from ironic.console.container.base import BaseConsoleContainer
from kubernetes.client.exceptions import ApiException

from bmc_console_kit.core.kube import (
    Sessions,
    read_credentials,
    ready,
    session_document,
    stable_name,
)


class Provider(BaseConsoleContainer):
    provider_name = "consolekit"
    console_type = "Graphical"

    def __init__(self):
        path = os.environ.get("CONSOLEKIT_IRONIC_CONFIG", "/etc/consolekit/ironic.json")
        self.config = json.loads(Path(path).read_text())
        self.sessions = Sessions(self.config["namespace"])
        self.entry = self.config["entryPointRef"]
        self.deployment = self.config["deploymentID"]
        self.conductor = self.config["conductor"]
        if self.conductor != CONF.host:
            raise self.failure("conductor binding mismatch")

    def failure(self, reason):
        return ConsoleContainerError(provider=self.provider_name, reason=reason)

    def key(self, task):
        return stable_name("ironic", self.deployment, self.conductor, task.node.uuid)

    def get(self, name):
        try:
            result = self.sessions.get(name)
        except ApiException as error:
            if error.status == 404:
                return None
            raise
        if not self.owns(result):
            raise self.failure("entry point binding mismatch")
        return result

    def owns(self, session):
        spec = session["spec"]
        source = spec["sourceRef"]
        return (
            spec.get("consoleType", "Graphical") == self.console_type
            and spec["entryPointRef"] == self.entry
            and source["deploymentID"] == self.deployment
            and source["kind"] == "ironic"
            and session["metadata"].get("annotations", {}).get("consolekit.io/conductor")
            == self.conductor
        )

    def start_container(self, task, app_name, app_info):
        session = None
        try:
            if app_name != "redfish-graphical":
                raise self.failure("unsupported console application")
            key = self.key(task)
            binding = self.config["nodes"][task.node.uuid]
            address = urlsplit(app_info["address"])
            expected = binding["endpoint"]
            if (
                address.scheme != "https"
                or address.hostname not in {expected["address"], expected.get("server_name")}
                or (address.port or 443) != expected["port"]
            ):
                raise self.failure("approved BMC endpoint mismatch")
            existing = self.get(key)
            if existing and existing.get("status", {}).get("phase") == "Closed":
                self.sessions.delete_closed(existing)
                existing = None
            if existing and existing["spec"]["desiredState"] == "Closed":
                raise self.failure("previous session is closing")
            credentials = read_credentials(Path(binding["caDirectory"]))
            credentials.update(username=app_info["username"], password=app_info["password"])
            document = session_document(
                key,
                binding,
                "ReadOnly"
                if (CONF.vnc.read_only or binding.get("readOnly", True))
                else "ReadWrite",
                binding["maxDurationSeconds"],
                {"consolekit.io/conductor": self.conductor},
            )
            session = self.sessions.create(document)
            self.sessions.install_secret(session, credentials)
            max_wait = min(40, int(self.config.get("startupTimeoutSeconds", 35)))
            deadline = time.monotonic() + max_wait
            while time.monotonic() < deadline:
                current = self.get(key)
                if current is None or current["metadata"]["uid"] != session["metadata"]["uid"]:
                    raise self.failure("session identity changed")
                if ready(current):
                    endpoint = current["status"]["endpoint"]
                    return endpoint["host"], endpoint["port"]
                if current.get("status", {}).get("phase") in ("Closing", "Closed"):
                    break
                time.sleep(0.75)
            raise self.failure("session did not become ready")
        except Exception:  # noqa: BLE001
            if session is not None:
                try:
                    current = self.get(session["metadata"]["name"])
                    if current and current["metadata"]["uid"] == session["metadata"]["uid"]:
                        self.sessions.close(current)
                except Exception:  # noqa: BLE001
                    raise self.failure(
                        "session start failed and close could not be confirmed"
                    ) from None
            raise self.failure("session start did not complete") from None

    def stop_container(self, task):
        try:
            session = self.get(self.key(task))
            if session is None:
                return
            session = self.sessions.close(session)
            self.wait_for_close(session)
        except Exception:  # noqa: BLE001
            raise self.failure("session cleanup could not be confirmed") from None

    def wait_for_close(self, session):
        metadata = session["metadata"]
        deadline = time.monotonic() + min(20, int(self.config.get("stopTimeoutSeconds", 15)))
        while time.monotonic() < deadline:
            current = self.get(metadata["name"])
            if (
                current
                and current["metadata"]["uid"] == metadata["uid"]
                and current.get("status", {}).get("phase") == "Closed"
            ):
                return
            time.sleep(0.75)
        raise self.failure("session cleanup is pending")

    def stop_all_containers(self):
        try:
            accepted = []
            for session in self.sessions.list():
                if self.owns(session):
                    accepted.append(self.sessions.close(session))
            for session in accepted:
                self.wait_for_close(session)
        except Exception:  # noqa: BLE001
            raise self.failure("one or more conductor sessions could not be closed") from None

    def is_stopped(self, task):
        try:
            session = self.get(self.key(task))
            return session is None or session.get("status", {}).get("phase") == "Closed"
        except Exception:  # noqa: BLE001
            raise self.failure("session state could not be determined") from None
