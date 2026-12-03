# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

from copy import deepcopy
from unittest.mock import Mock

import pytest
from kubernetes.client import ApiClient, CoreV1Api, CustomObjectsApi
from kubernetes.client.exceptions import ApiException

from bmc_console_kit.core.kube import Sessions


@pytest.fixture
def sessions():
    client = Sessions.__new__(Sessions)
    client.namespace = "test"
    client.objects = Mock(spec_set=CustomObjectsApi)
    client.core = Mock(spec_set=CoreV1Api)
    return client


@pytest.fixture
def document():
    return {
        "metadata": {"name": "session", "annotations": {"consolekit.io/owner": "owner"}},
        "spec": {
            "desiredState": "Open",
            "accessMode": "ReadOnly",
            "credentialsSecretRef": "session",
        },
    }


def test_delete_closed_passes_preconditions_to_the_kubernetes_client():
    api = Mock(spec=ApiClient())
    sessions = Sessions.__new__(Sessions)
    sessions.namespace = "test"
    sessions.objects = CustomObjectsApi(api)

    api.call_api.side_effect = [{}, ApiException(status=404)]
    sessions.delete_closed(
        {
            "metadata": {"name": "old-session", "uid": "old-uid", "resourceVersion": "12"},
            "status": {"phase": "Closed"},
        }
    )

    request, observation = api.call_api.call_args_list
    assert observation.args[1] == "GET"
    assert request.args[1] == "DELETE"
    assert request.args[2]["name"] == "old-session"
    assert request.kwargs["body"].preconditions.uid == "old-uid"
    assert request.kwargs["body"].preconditions.resource_version == "12"


@pytest.mark.parametrize("replacement", [ApiException(status=404), {"metadata": {"uid": "new"}}])
def test_reopen_waits_for_old_uid_to_disappear(sessions, monkeypatch, replacement):
    old = {
        "metadata": {"name": "session", "uid": "old", "resourceVersion": "1"},
        "status": {"phase": "Closed"},
    }
    sessions.objects.get_namespaced_custom_object.side_effect = [old, replacement]
    sleep = Mock()
    monkeypatch.setattr("bmc_console_kit.core.kube.time.sleep", sleep)
    sessions.delete_closed(old)
    sleep.assert_called_once()
    sessions.objects.delete_namespaced_custom_object.assert_called_once()


def test_reopen_bounds_wait_for_finalization(sessions, monkeypatch):
    old = {
        "metadata": {"name": "session", "uid": "old", "resourceVersion": "1"},
        "status": {"phase": "Closed"},
    }
    sessions.objects.get_namespaced_custom_object.return_value = old
    monkeypatch.setattr("bmc_console_kit.core.kube.time.monotonic", Mock(side_effect=[10, 15]))
    with pytest.raises(TimeoutError, match="deletion is pending"):
        sessions.delete_closed(old)
    sessions.objects.delete_namespaced_custom_object.assert_called_once()


def test_create_retry_returns_original_closed_session(sessions, document):
    existing = deepcopy(document)
    existing["metadata"]["uid"] = "original"
    existing["spec"]["desiredState"] = "Closed"
    sessions.objects.create_namespaced_custom_object.side_effect = ApiException(status=409)
    sessions.objects.get_namespaced_custom_object.return_value = existing

    assert sessions.create(document) is existing
    assert existing["spec"]["desiredState"] == "Closed"


@pytest.mark.parametrize("field", ["accessMode", "owner"])
def test_create_retry_rejects_different_request(sessions, document, field):
    existing = deepcopy(document)
    if field == "accessMode":
        existing["spec"]["accessMode"] = "ReadWrite"
    else:
        existing["metadata"]["annotations"]["consolekit.io/owner"] = "another-owner"
    sessions.objects.create_namespaced_custom_object.side_effect = ApiException(status=409)
    sessions.objects.get_namespaced_custom_object.return_value = existing

    with pytest.raises(ValueError, match="idempotency key already used"):
        sessions.create(document)


def test_close_uses_resource_version_and_retries_are_noop(sessions, document):
    document["metadata"]["resourceVersion"] = "17"
    closed = deepcopy(document)
    closed["spec"]["desiredState"] = "Closed"
    sessions.objects.patch_namespaced_custom_object.return_value = closed

    assert sessions.close(document) is closed
    assert sessions.close(closed) is closed
    patch = sessions.objects.patch_namespaced_custom_object
    patch.assert_called_once()
    assert patch.call_args.args[-1] == {
        "metadata": {"resourceVersion": "17"},
        "spec": {"desiredState": "Closed"},
    }


def test_install_secret_binds_immutable_credentials_to_session_uid(sessions, document):
    document["metadata"]["uid"] = "original"
    credentials = {"username": "fixture-user", "password": "fixture-password"}

    sessions.install_secret(document, credentials)

    namespace, secret = sessions.core.create_namespaced_secret.call_args.args
    assert namespace == "test"
    assert secret.immutable is True
    assert secret.string_data == credentials
    assert secret.metadata.labels == {"consolekit.io/session-secret": "true"}
    assert secret.metadata.name == "session"
    (owner,) = secret.metadata.owner_references
    assert (owner.kind, owner.name, owner.uid) == ("ConsoleSession", "session", "original")


@pytest.mark.parametrize("closing", ["closed", "deleted"])
def test_install_secret_skips_closing_session(sessions, document, closing):
    if closing == "closed":
        document["spec"]["desiredState"] = "Closed"
    else:
        document["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"

    sessions.install_secret(document, {})

    sessions.core.create_namespaced_secret.assert_not_called()


def test_install_secret_retry_detects_replaced_session(sessions, document):
    document["metadata"]["uid"] = "original"
    sessions.core.create_namespaced_secret.side_effect = ApiException(status=409)
    sessions.objects.get_namespaced_custom_object.return_value = {
        "metadata": {"uid": "replacement"}
    }

    with pytest.raises(ValueError, match="session instance was replaced"):
        sessions.install_secret(document, {})


def test_delete_requires_confirmed_cleanup(sessions, document):
    document["status"] = {"phase": "Closing"}

    with pytest.raises(ValueError, match="cleanup is unconfirmed"):
        sessions.delete_closed(document)

    sessions.objects.delete_namespaced_custom_object.assert_not_called()
