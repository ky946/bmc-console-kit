# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the optional compute class without installing Nova on the developer host."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest


class NovaError(Exception):
    def __init__(self, **details):
        super().__init__(details)


@pytest.fixture
def compute(monkeypatch):
    class Upstream:
        def get_serial_console(self, context, instance):
            return "upstream driver"

    for name, fields in {
        "nova": {
            "exception": SimpleNamespace(
                InstanceNotFound=NovaError, ConsoleTypeUnavailable=NovaError
            )
        },
        "nova.console.type": {"ConsoleSerial": lambda **kw: kw},
        "nova.virt.ironic.driver": {"IronicDriver": Upstream},
        "openstack": {"exceptions": SimpleNamespace(SDKException=OSError)},
    }.items():
        module = ModuleType(name)
        vars(module).update(fields)
        monkeypatch.setitem(sys.modules, name, module)
    path = Path(__file__).parents[1] / "bmc_console_kit/integrations/nova_serial.py"
    spec = importlib.util.spec_from_file_location("test_compute_driver", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    driver = module.ConsoleKitIronicDriver()
    node = SimpleNamespace(id="node", instance_id="instance", console_interface="consolekit-serial")
    driver._validate_instance_and_node = Mock(return_value=SimpleNamespace(id="node"))
    driver.ironic_connection = Mock()
    driver.ironic_connection.get_node.return_value = node
    host = "ck-run-" + "a" * 32 + ".consolekit.svc"
    driver.ironic_connection.get_node_console.return_value = {
        "console_enabled": True,
        "console_info": {"type": "socat", "url": f"tcp://{host}:5901"},
    }
    return driver, node, host, SimpleNamespace(uuid="instance")


def test_repeated_request_and_initial_enable(compute):
    driver, _, host, instance = compute
    api = driver.ironic_connection
    ready = api.get_node_console.return_value
    api.get_node_console.side_effect = [{"console_enabled": False}, ready, ready]
    for _ in range(2):
        assert driver.get_serial_console(None, instance) == {"host": host, "port": 5901}
    api.enable_node_console.assert_called_once_with("node")
    api.disable_node_console.assert_not_called()


def test_fallback_and_reassignment(compute):
    driver, node, _, instance = compute
    node.console_interface = "ipmitool-socat"
    assert driver.get_serial_console(None, instance) == "upstream driver"
    node.instance_id = "new-tenant"
    with pytest.raises(NovaError):
        driver.get_serial_console(None, instance)
    driver.ironic_connection.get_node_console.assert_not_called()


@pytest.mark.parametrize(
    "url", ["tcp://other.svc:5901", "tcp://ck-run-" + "a" * 32 + ".site.svc:5901/x"]
)
def test_unapproved_native_endpoint(compute, url):
    driver, _, _, instance = compute
    driver.ironic_connection.get_node_console.return_value["console_info"]["url"] = url
    with pytest.raises(NovaError):
        driver.get_serial_console(None, instance)
