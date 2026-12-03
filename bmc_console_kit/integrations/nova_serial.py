# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in Nova Ironic compute driver for ConsoleKit's UID-bound serial endpoints."""

import re
from time import monotonic, sleep
from urllib.parse import urlsplit

from nova import exception
from nova.console.type import ConsoleSerial
from nova.virt.ironic.driver import IronicDriver
from openstack import exceptions as sdk_exc

RUNTIME = re.compile(r"ck-run-[0-9a-f]{32}\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.svc")


class ConsoleKitIronicDriver(IronicDriver):
    def get_serial_console(self, context, instance):
        node = self._validate_instance_and_node(instance)
        try:
            # Nova filters the initial node query and omits console_interface.
            node = self.ironic_connection.get_node(
                node.id, fields=["uuid", "instance_uuid", "console_interface"]
            )
            if node.instance_id != instance.uuid:
                raise exception.InstanceNotFound(instance_id=instance.uuid)
            if node.console_interface != "consolekit-serial":
                return super().get_serial_console(context, instance)
            result = self.ironic_connection.get_node_console(node.id)
            if not result["console_enabled"]:
                self.ironic_connection.enable_node_console(node.id)
                deadline = monotonic() + 45
                while monotonic() < deadline:
                    result = self.ironic_connection.get_node_console(node.id)
                    if result["console_enabled"]:
                        break
                    sleep(0.5)
            info = result.get("console_info") or {}
            uri = urlsplit(info.get("url", ""))
            if (
                result["console_enabled"]
                and info.get("type") == "socat"
                and uri.scheme == "tcp"
                and RUNTIME.fullmatch(uri.hostname or "")
                and uri.port == 5901
                and not (uri.username or uri.password or uri.path or uri.query or uri.fragment)
            ):
                return ConsoleSerial(host=uri.hostname, port=uri.port)
        except (sdk_exc.SDKException, ValueError, KeyError, TypeError):
            pass
        raise exception.ConsoleTypeUnavailable(console_type="serial")
