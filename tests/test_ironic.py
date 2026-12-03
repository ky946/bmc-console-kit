# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import pytest
from kubernetes.client.exceptions import ApiException

from bmc_console_kit.core.kube import Sessions, session_document


class ConsoleError(Exception):
    def __init__(self, *, provider, reason):
        super().__init__(f"{provider}: {reason}")


@pytest.fixture
def provider(monkeypatch, tmp_path):
    # Ironic is an optional deployment dependency. Stub only its imported interfaces.
    conf = SimpleNamespace(host="conductor", vnc=SimpleNamespace(read_only=False))
    for name, exports in {
        "ironic.common.exception": {"ConsoleContainerError": ConsoleError},
        "ironic.conf": {"CONF": conf},
        "ironic.console.container.base": {"BaseConsoleContainer": object},
    }.items():
        module = ModuleType(name)
        vars(module).update(exports)
        monkeypatch.setitem(sys.modules, name, module)

    path = Path(__file__).resolve().parents[1] / "bmc_console_kit" / "integrations" / "ironic.py"
    spec = importlib.util.spec_from_file_location("consolekit_ironic_unit", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    client = Mock(spec_set=Sessions)
    monkeypatch.setattr(module, "Sessions", lambda namespace: client)
    now = 0.0

    def sleep(delay):
        nonlocal now
        now += delay

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    (tmp_path / "ca.crt").write_text("fixture CA")
    config = tmp_path / "ironic.json"
    config.write_text(
        json.dumps(
            {
                "namespace": "test",
                "entryPointRef": "ironic",
                "deploymentID": "site",
                "conductor": "conductor",
                "stopTimeoutSeconds": 2,
                "nodes": {
                    "node": {
                        "sourceRef": {
                            "kind": "ironic",
                            "deploymentID": "site",
                            "resourceID": "node",
                        },
                        "targetRef": {"authorityRef": "site", "id": "node"},
                        "entryPointRef": "ironic",
                        "backend": "ami",
                        "profileRef": "ami-v1",
                        "endpoint": {"address": "192.0.2.10", "port": 443},
                        "caDirectory": str(tmp_path),
                        "readOnly": False,
                        "maxDurationSeconds": 120,
                    }
                },
            }
        )
    )
    monkeypatch.setenv("CONSOLEKIT_IRONIC_CONFIG", str(config))
    return module.Provider(), conf


@pytest.fixture
def task():
    return SimpleNamespace(node=SimpleNamespace(uuid="node"))


def session_for(provider, task, uid, phase="Ready"):
    document = session_document(
        provider.key(task),
        provider.config["nodes"][task.node.uuid],
        "ReadWrite",
        120,
        {"consolekit.io/conductor": "conductor"},
    )
    document["metadata"].update(uid=uid, generation=1, resourceVersion="5")
    document["status"] = {
        "phase": phase,
        "observedGeneration": 1,
        "sessionUID": uid,
        "endpoint": {"host": "runtime.test.svc", "port": 5900},
    }
    if phase in ("Closing", "Closed"):
        document["spec"]["desiredState"] = "Closed"
    return document


def start(provider, task, address="https://192.0.2.10"):
    return provider.start_container(
        task,
        "redfish-graphical",
        {"address": address, "username": "fixture-user", "password": "fixture-password"},
    )


def test_start_after_confirmed_close_creates_new_uid_and_honors_ironic_read_only(provider, task):
    adapter, conf = provider
    conf.vnc.read_only = True
    old = session_for(adapter, task, "old", "Closed")
    new = session_for(adapter, task, "new")
    new["spec"]["accessMode"] = "ReadOnly"
    adapter.sessions.get.side_effect = [old, new]
    adapter.sessions.create.return_value = new

    assert start(adapter, task) == ("runtime.test.svc", 5900)

    adapter.sessions.delete_closed.assert_called_once_with(old)
    document = adapter.sessions.create.call_args.args[0]
    assert document["spec"] == new["spec"]
    adapter.sessions.install_secret.assert_called_once_with(
        new, {"username": "fixture-user", "password": "fixture-password", "ca.crt": "fixture CA"}
    )
    changes = [c[0] for c in adapter.sessions.mock_calls if c[0] != "get"]
    assert changes == ["delete_closed", "create", "install_secret"]


def test_start_requires_approved_endpoint(provider, task):
    adapter, _ = provider

    with pytest.raises(ConsoleError, match="session start did not complete"):
        start(adapter, task, "https://192.0.2.11")

    assert adapter.sessions.mock_calls == []


def test_failed_start_leaves_replacement_session_open(provider, task):
    adapter, _ = provider
    original = session_for(adapter, task, "original", "Pending")
    replacement = session_for(adapter, task, "replacement")
    adapter.sessions.get.side_effect = [ApiException(status=404), replacement, replacement]
    adapter.sessions.create.return_value = original

    with pytest.raises(ConsoleError, match="session start did not complete"):
        start(adapter, task)

    adapter.sessions.close.assert_not_called()


def test_stop_waits_for_cleanup_confirmation(provider, task):
    adapter, _ = provider
    opened = session_for(adapter, task, "original")
    closing = session_for(adapter, task, "original", "Closing")
    closed = session_for(adapter, task, "original", "Closed")
    adapter.sessions.get.side_effect = [opened, closing, closed]
    adapter.sessions.close.return_value = closing

    adapter.stop_container(task)

    adapter.sessions.close.assert_called_once_with(opened)
    assert adapter.sessions.get.call_args_list == [call(adapter.key(task))] * 3


def test_stop_requires_confirmation_for_the_original_session(provider, task):
    adapter, _ = provider
    opened = session_for(adapter, task, "original")
    closing = session_for(adapter, task, "original", "Closing")
    replacement = session_for(adapter, task, "replacement", "Closed")
    adapter.sessions.get.side_effect = [opened, replacement, replacement, replacement]
    adapter.sessions.close.return_value = closing

    with pytest.raises(ConsoleError, match="session cleanup could not be confirmed"):
        adapter.stop_container(task)

    adapter.sessions.close.assert_called_once_with(opened)


@pytest.mark.parametrize("phase", ["Pending", "Closing", "Closed", None])
def test_is_stopped_distinguishes_cleanup_from_intermediate_state(provider, task, phase):
    adapter, _ = provider
    if phase is None:
        adapter.sessions.get.side_effect = ApiException(status=404)
    else:
        adapter.sessions.get.return_value = session_for(adapter, task, "original", phase)

    assert adapter.is_stopped(task) is (phase in ("Closed", None))
