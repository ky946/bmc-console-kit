# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from kubernetes.client.exceptions import ApiException

from bmc_console_kit.core.kube import runtime_name, session_document
from tests.test_ironic import provider, task  # noqa: F401


@pytest.fixture
def serial(provider, task, monkeypatch, tmp_path):  # noqa: F811
    task.node.instance_uuid = "instance"
    graphical, _ = provider
    for name, exports in {
        "ironic.drivers": {"base": SimpleNamespace(ConsoleInterface=object)},
        "ironic.drivers.ipmi": {"IPMIHardware": object},
        "ironic.drivers.redfish": {"RedfishHardware": object},
        "bmc_console_kit.integrations.ironic": {"Provider": type(graphical)},
    }.items():
        mod = ModuleType(name)
        vars(mod).update(exports)
        monkeypatch.setitem(sys.modules, name, mod)
    path = Path(__file__).parents[1] / "bmc_console_kit/integrations/ironic_serial.py"
    spec = importlib.util.spec_from_file_location("serial_iface", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    p = mod.SerialProvider()
    p.config["serialNodes"] = {
        "node": {
            **p.config["nodes"]["node"],
            "consoleType": "Serial",
            "backend": "serial-tcp",
            "credentialsDirectory": str(tmp_path),
        }
    }
    monkeypatch.setattr(mod, "SerialProvider", lambda: p)
    return p, mod.SerialConsole()


def test_serial_driver_repeated_lookup_preserves_original_uid(serial, task):  # noqa: F811
    p, driver = serial
    doc = session_document(
        p.key(task),
        p.binding(task),
        "ReadWrite",
        120,
        {"consolekit.io/conductor": p.conductor, "consolekit.io/allocation": "instance"},
    )
    doc["metadata"].update(uid="one", generation=1)
    host = runtime_name("one") + ".test.svc"
    doc["status"] = {
        "phase": "Ready",
        "observedGeneration": 1,
        "sessionUID": "one",
        "expiresAt": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
        "endpoint": {"host": host, "port": 5901, "transport": "serial-raw"},
    }
    p.sessions.get.return_value = doc
    driver.validate(task)
    driver.start_console(task)
    for _ in range(2):
        assert driver.get_console(task) == {"type": "socat", "url": f"tcp://{host}:5901"}
    p.sessions.create.assert_not_called()
    p.sessions.close.assert_not_called()
    task.node.instance_uuid = "reassigned"
    with pytest.raises(Exception, match="allocation has changed"):
        driver.get_console(task)
    task.node.instance_uuid = "instance"
    doc["status"]["endpoint"]["transport"] = "serial-gateway-v1"
    with pytest.raises(Exception, match="invalid serial route"):
        driver.get_console(task)
    doc["status"]["endpoint"]["transport"] = "serial-raw"
    doc["status"]["expiresAt"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    with pytest.raises(Exception, match="serial session expired"):
        driver.get_console(task)


def test_native_reopen_and_safe_close(serial, task):  # noqa: F811
    p, driver = serial

    def document(uid, phase):
        d = session_document(
            p.key(task),
            p.binding(task),
            "ReadWrite",
            120,
            {"consolekit.io/conductor": p.conductor, "consolekit.io/allocation": "instance"},
        )
        d["metadata"].update(uid=uid, generation=1)
        d["status"] = {
            "phase": phase,
            "sessionUID": uid,
            "observedGeneration": 1,
            "expiresAt": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
            "endpoint": {
                "host": runtime_name(uid) + ".test.svc",
                "port": 5901,
                "transport": "serial-raw",
            },
        }
        return d

    old = document("old", "Closed")
    new = document("new", "Ready")
    closed = document("new", "Closed")
    p.sessions.get.side_effect = [old, new, new, closed]
    p.sessions.create.return_value = new
    p.sessions.close.return_value = new
    driver.start_console(task)
    p.sessions.delete_closed.assert_called_once_with(old)
    p.sessions.install_secret.assert_called_once()
    driver.stop_console(task)
    p.sessions.close.assert_called_once_with(new)


@pytest.mark.parametrize(("phase", "desired"), [("Closing", "Open"), ("Ready", "Closed")])
def test_native_start_waits_for_in_progress_cleanup(serial, task, phase, desired):  # noqa: F811
    serial_provider, driver = serial
    doc = session_document(
        serial_provider.key(task),
        serial_provider.binding(task),
        "ReadOnly",
        120,
        {"consolekit.io/conductor": serial_provider.conductor},
    )
    doc["metadata"]["uid"] = "old"
    doc["spec"]["desiredState"] = desired
    doc["status"] = {"phase": phase}
    serial_provider.sessions.get.return_value = doc
    with pytest.raises(Exception, match="previous serial session is closing"):
        driver.start_console(task)
    serial_provider.sessions.create.assert_not_called()
    serial_provider.sessions.install_secret.assert_not_called()
    serial_provider.sessions.close.assert_not_called()


@pytest.mark.parametrize("same_uid", [True, False])
def test_failed_serial_start_closes_only_its_original_session(serial, task, same_uid):  # noqa: F811
    serial_provider, driver = serial
    original = {"metadata": {"uid": "original"}}
    current = session_document(
        serial_provider.key(task),
        serial_provider.binding(task),
        "ReadOnly",
        120,
        {"consolekit.io/conductor": serial_provider.conductor},
    )
    current["metadata"]["uid"] = "original" if same_uid else "replacement"
    serial_provider.sessions.create.return_value = original
    serial_provider.sessions.get.side_effect = [ApiException(status=404), current]
    serial_provider.sessions.install_secret.side_effect = OSError("fixture credential setup error")
    with pytest.raises(Exception, match="serial session did not become ready"):
        driver.start_console(task)
    if same_uid:
        serial_provider.sessions.close.assert_called_once_with(current)
    else:
        serial_provider.sessions.close.assert_not_called()
