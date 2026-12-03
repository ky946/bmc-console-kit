# Copyright (c) 2026 WISTRON, Inc.
# SPDX-License-Identifier: Apache-2.0

"""Diagnose a Kubernetes session and submit verified recovery evidence."""

import re
from typing import NamedTuple

from kubernetes.client.exceptions import ApiException

from bmc_console_kit.core.kube import TIMEOUT, Sessions, claim_name, runtime_name

RECOVERABLE_REASONS = ("RuntimeCleanupUnknown", "UpstreamCleanupUnknown")


class RecoveryError(Exception):
    pass


class Observations(NamedTuple):
    session: dict
    claim: object | None
    pod: object | None


def observe(sessions: Sessions, name: str) -> Observations:
    session = sessions.get(name)
    uid = session["metadata"]["uid"]
    try:
        claim = sessions.core.read_namespaced_config_map(
            claim_name(session["spec"]["targetRef"]), sessions.namespace, _request_timeout=TIMEOUT
        )
    except ApiException as error:
        if error.status != 404:
            raise
        claim = None
    try:
        pod = sessions.core.read_namespaced_pod(
            runtime_name(uid), sessions.namespace, _request_timeout=TIMEOUT
        )
    except ApiException as error:
        if error.status != 404:
            raise
        pod = None
    return Observations(session, claim, pod)


def diagnose(sessions: Sessions, name: str) -> dict:
    session, claim, pod = observe(sessions, name)
    metadata, status = session["metadata"], session.get("status", {})
    return {
        "namespace": sessions.namespace,
        "name": metadata["name"],
        "uid": metadata["uid"],
        "phase": status.get("phase"),
        "reason": status.get("reason"),
        "runtime": {"name": pod.metadata.name, "uid": pod.metadata.uid, "phase": pod.status.phase}
        if pod
        else None,
        "claim": {
            "name": claim.metadata.name,
            "uid": claim.metadata.uid,
            "holder": (claim.data or {}).get("holder"),
            "recordedPodUID": (claim.data or {}).get("podUID"),
        }
        if claim
        else None,
    }


def recover(sessions: Sessions, name: str, uid: str, evidence: str, *, apply: bool = False) -> dict:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", evidence) is None:
        raise RecoveryError("provide an incident or evidence reference")
    session, claim, pod = observe(sessions, name)
    metadata, status = session["metadata"], session.get("status", {})
    if (
        metadata["uid"] != uid
        or status.get("sessionUID") != uid
        or status.get("phase") != "Closing"
        or status.get("reason") not in RECOVERABLE_REASONS
    ):
        raise RecoveryError("session is not the specified instance awaiting verified cleanup")
    if claim is None or not claim.data or claim.metadata.deletion_timestamp:
        raise RecoveryError("target claim is missing or being deleted")
    if (
        claim.data.get("holder") != uid
        or claim.data.get("session") != name
        or claim.data.get("attempt") != runtime_name(uid)
        or claim.data.get("cleanup") == "confirmed"
    ):
        raise RecoveryError("target claim does not match the outstanding runtime attempt")
    if pod is not None and (
        pod.status.phase not in ("Succeeded", "Failed")
        or pod.metadata.uid != claim.data.get("podUID")
        or not any(
            owner.kind == "ConsoleSession" and owner.name == name and owner.uid == uid
            for owner in pod.metadata.owner_references or ()
        )
    ):
        raise RecoveryError("an unconfirmed or different runtime Pod is still present")
    result = {
        "sessionUID": uid,
        "claim": claim.metadata.name,
        "evidence": evidence,
        "applied": apply,
    }
    if apply:
        # The operator owns cleanup. Update only this observed claim, even if it
        # was released and recreated with the same name before the API call.
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": claim.metadata.uid},
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": claim.metadata.resource_version,
            },
            {"op": "add", "path": "/data/recoveryEvidence", "value": evidence},
            {"op": "add", "path": "/data/cleanup", "value": "confirmed"},
        ]
        sessions.core.patch_namespaced_config_map(
            claim.metadata.name, sessions.namespace, patch, _request_timeout=TIMEOUT
        )
    return result
