# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Native Ironic host serial interface. Only Nova's private serial proxy dials this port."""

import logging
import time
from datetime import UTC, datetime
from pathlib import Path

from ironic.drivers import base
from ironic.drivers.ipmi import IPMIHardware
from ironic.drivers.redfish import RedfishHardware

from bmc_console_kit.core.kube import (
    read_credentials,
    ready,
    runtime_name,
    session_document,
    stable_name,
)
from bmc_console_kit.integrations.ironic import Provider


class SerialProvider(Provider):
    console_type = "Serial"

    def key(self, task):
        return stable_name("ironic-serial", self.deployment, self.conductor, task.node.uuid)

    def binding(self, task):
        binding = self.config.get("serialNodes", {}).get(task.node.uuid, {})
        if (
            binding.get("consoleType") != "Serial"
            or binding.get("entryPointRef") != self.entry
            or binding.get("sourceRef")
            != {"kind": "ironic", "deploymentID": self.deployment, "resourceID": task.node.uuid}
        ):
            raise self.failure("no approved serial binding")
        return binding

    def endpoint(self, task, session):
        if not session or not ready(session):
            raise self.failure("serial session unavailable")
        expiry = datetime.fromisoformat(session["status"]["expiresAt"])
        if expiry <= datetime.now(UTC):
            raise self.failure("serial session expired")
        allocation = session["metadata"].get("annotations", {}).get("consolekit.io/allocation")
        if allocation != (task.node.instance_uuid or "unallocated"):
            raise self.failure("serial allocation has changed")
        endpoint = session["status"].get("endpoint", {})
        host = runtime_name(session["metadata"]["uid"]) + "." + self.config["namespace"] + ".svc"
        if (endpoint.get("host"), endpoint.get("port"), endpoint.get("transport")) != (
            host,
            5901,
            "serial-raw",
        ):
            raise self.failure("invalid serial route")
        return {"type": "socat", "url": f"tcp://{host}:5901"}

    def start(self, task):
        binding = self.binding(task)
        key = self.key(task)
        previous = self.get(key)
        phase = (previous or {}).get("status", {}).get("phase")
        if phase == "Closed":
            self.sessions.delete_closed(previous)
        elif previous and ready(previous):
            self.endpoint(task, previous)
            return
        elif previous and (phase == "Closing" or previous["spec"]["desiredState"] != "Open"):
            raise self.failure("previous serial session is closing")
        doc = session_document(
            key,
            binding,
            "ReadOnly" if binding.get("readOnly", True) else "ReadWrite",
            binding["maxDurationSeconds"],
            {
                "consolekit.io/conductor": self.conductor,
                "consolekit.io/allocation": task.node.instance_uuid or "unallocated",
            },
        )
        session = self.sessions.create(doc)
        try:
            self.sessions.install_secret(
                session, read_credentials(Path(binding["credentialsDirectory"]))
            )
            deadline = time.monotonic() + min(40, self.config.get("startupTimeoutSeconds", 35))
            while time.monotonic() < deadline:
                current = self.get(key)
                if not current or current["metadata"]["uid"] != session["metadata"]["uid"]:
                    break
                if ready(current):
                    self.endpoint(task, current)
                    return
                if current.get("status", {}).get("phase") in ("Closing", "Closed"):
                    break
                time.sleep(0.5)
        except Exception:  # noqa: BLE001 - close the original UID on a failed startup
            logging.getLogger(__name__).warning("SerialSessionStartupFailed")
        current = self.get(key)
        if current and current["metadata"]["uid"] == session["metadata"]["uid"]:
            self.sessions.close(current)
        raise self.failure("serial session did not become ready")


class SerialConsole(base.ConsoleInterface):
    def get_properties(self):
        return {}

    def validate(self, task):
        SerialProvider().binding(task)

    def start_console(self, task):
        SerialProvider().start(task)

    def get_console(self, task):
        provider = SerialProvider()
        provider.binding(task)
        return provider.endpoint(task, provider.get(provider.key(task)))

    def stop_console(self, task):
        SerialProvider().stop_container(task)


class SerialRedfishHardware(RedfishHardware):
    @property
    def supported_console_interfaces(self):
        return [*super().supported_console_interfaces, SerialConsole]


class SerialIPMIHardware(IPMIHardware):
    @property
    def supported_console_interfaces(self):
        return [*super().supported_console_interfaces, SerialConsole]
