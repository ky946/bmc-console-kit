# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Kubernetes session producer and observer helpers."""

import asyncio
import hashlib
import json
import time
from pathlib import Path

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

GROUP = "consolekit.io"
VERSION = "v1alpha1"
PLURAL = "consolesessions"
TIMEOUT = 3


def stable_name(*parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode()).hexdigest()
    return "ck-" + digest[:48]


def runtime_name(uid: str) -> str:
    return "ck-run-" + hashlib.sha256(uid.encode()).hexdigest()[:32]


def claim_name(target: dict) -> str:
    # Match the operator's encoding/json serialization of its Target struct.
    canonical = json.dumps(
        {"authorityRef": target["authorityRef"], "id": target["id"]},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    for char in "<>&\u2028\u2029":
        canonical = canonical.replace(char, f"\\u{ord(char):04x}")
    return "ck-claim-" + hashlib.sha256(canonical.encode()).hexdigest()[:48]


def session_document(name, binding, access, duration, annotations=None):
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "ConsoleSession",
        "metadata": {"name": name, "annotations": annotations or {}},
        "spec": {
            "targetRef": binding["targetRef"],
            "consoleType": binding.get("consoleType", "Graphical"),
            "sourceRef": binding["sourceRef"],
            "entryPointRef": binding["entryPointRef"],
            "backendRef": {"name": binding["backend"]},
            "profileRef": binding["profileRef"],
            "credentialsSecretRef": name,
            "accessMode": access,
            "maxDurationSeconds": duration,
            "desiredState": "Open",
        },
    }


def ready(session: dict) -> bool:
    metadata, status = session["metadata"], session.get("status", {})
    return (
        not metadata.get("deletionTimestamp")
        and session["spec"]["desiredState"] == "Open"
        and status.get("phase") == "Ready"
        and status.get("observedGeneration") == metadata.get("generation")
        and status.get("sessionUID") == metadata["uid"]
    )


class Sessions:
    def __init__(self, namespace: str, api_client=None):
        if api_client is None:
            config.load_incluster_config()
        self.namespace = namespace
        self.objects = client.CustomObjectsApi(api_client)
        self.core = client.CoreV1Api(api_client)

    def get(self, name: str) -> dict:
        return self.objects.get_namespaced_custom_object(
            GROUP, VERSION, self.namespace, PLURAL, name, _request_timeout=TIMEOUT
        )

    def list(self) -> list[dict]:
        return self.objects.list_namespaced_custom_object(
            GROUP, VERSION, self.namespace, PLURAL, _request_timeout=TIMEOUT
        )["items"]

    def create(self, doc: dict) -> dict:
        try:
            return self.objects.create_namespaced_custom_object(
                GROUP, VERSION, self.namespace, PLURAL, doc, _request_timeout=TIMEOUT
            )
        except ApiException as error:
            if error.status != 409:
                raise
        existing = self.get(doc["metadata"]["name"])
        original_spec = {**existing["spec"], "desiredState": "Open"}
        original_spec.setdefault("consoleType", "Graphical")
        if original_spec != {"consoleType": "Graphical", **doc["spec"]} or existing["metadata"].get(
            "annotations", {}
        ) != doc["metadata"].get("annotations", {}):
            raise ValueError("idempotency key already used")
        return existing

    def install_secret(self, session: dict, credentials: dict[str, str]) -> None:
        if session["spec"]["desiredState"] == "Closed" or session["metadata"].get(
            "deletionTimestamp"
        ):
            return
        metadata = session["metadata"]
        name = session["spec"]["credentialsSecretRef"]
        owner = client.V1OwnerReference(
            api_version=f"{GROUP}/{VERSION}",
            kind="ConsoleSession",
            name=metadata["name"],
            uid=metadata["uid"],
        )
        secret = client.V1Secret(
            metadata=client.V1ObjectMeta(
                name=name,
                owner_references=[owner],
                labels={"consolekit.io/session-secret": "true"},
            ),
            immutable=True,
            string_data=credentials,
        )
        try:
            self.core.create_namespaced_secret(self.namespace, secret, _request_timeout=TIMEOUT)
        except ApiException as error:
            if error.status != 409:
                raise
            # Admission verifies the live session both when creating and observing the retry.
            current = self.get(metadata["name"])
            if current["metadata"]["uid"] != metadata["uid"]:
                raise ValueError("session instance was replaced") from error

    def close(self, session: dict) -> dict:
        metadata = session["metadata"]
        if session["spec"]["desiredState"] == "Closed":
            return session
        return self.objects.patch_namespaced_custom_object(
            GROUP,
            VERSION,
            self.namespace,
            PLURAL,
            metadata["name"],
            {
                "metadata": {"resourceVersion": metadata["resourceVersion"]},
                "spec": {"desiredState": "Closed"},
            },
            _request_timeout=TIMEOUT,
        )

    def delete_closed(self, session: dict) -> None:
        if session.get("status", {}).get("phase") != "Closed":
            raise ValueError("cleanup is unconfirmed")
        metadata = session["metadata"]
        try:
            self.objects.delete_namespaced_custom_object(
                GROUP,
                VERSION,
                self.namespace,
                PLURAL,
                metadata["name"],
                body=client.V1DeleteOptions(
                    preconditions=client.V1Preconditions(
                        uid=metadata["uid"], resource_version=metadata["resourceVersion"]
                    )
                ),
                _request_timeout=TIMEOUT,
            )
        except ApiException as error:
            if error.status == 404:
                return
            raise

        # DELETE can return before finalization releases the deterministic name.
        deadline = time.monotonic() + 5
        while True:
            try:
                current = self.get(metadata["name"])
            except ApiException as error:
                if error.status == 404:
                    return
                raise
            if current["metadata"]["uid"] != metadata["uid"]:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("closed session deletion is pending")
            time.sleep(0.2)


def read_credentials(directory: Path) -> dict[str, str]:
    return {
        name: (directory / name).read_text()
        for name in ("username", "password", "ca.crt", "ssh-key", "known_hosts")
        if (directory / name).is_file()
    }


async def kube_call(function, *args):
    return await asyncio.to_thread(function, *args)
