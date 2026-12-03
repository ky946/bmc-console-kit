<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# Validate graphical consoles

Run `make test-unit` from the repository root, then follow the checks for
the console paths you deploy. Use a test target with a known screen and
a way to observe what input reaches the host.

## Browser and firmware

1. Start the [Compose fixture](firmware.md#fixture-smoke-test) and open the
   stock noVNC viewer. Check the first framebuffer against the fixture and
   send the test string once. Reconnect and check the target's text for
   missing or repeated input.
2. Run the OpenBMC reference test for TLS trust, Redfish login, KVM, read-only
   keyboard enforcement, and logout. Use the firmware profile procedure to
   run the same checks against a different image. [Reference test](firmware.md#required-openbmc-reference-test)
   and [other firmware](firmware.md#other-firmware)
3. On the intended hardware, verify video before the OS boots, keyboard and
   pointer input in a writable session, and cleanup after close. Open a
   read-only session and confirm that video still updates while input leaves
   the target unchanged.

## Kubernetes and Ironic

Install the charts on a disposable cluster and verify admission, target
ownership, the proxy route, and cleanup. For Ironic, open a viewer URL
issued by Ironic or the Horizon panel through your configured ingress. Test
each proxy mode you offer. During a rollout expected to preserve live
connections, verify that input still reaches the target through the original
browser connection. [Installation checks](deployment.md#verify-the-installation)

## Ironic expiry compatibility

Automatic retirement of an enabled console after the runtime expires
requires a conductor that checks the provider's `is_stopped()` hook.
Set a short lifetime on a disposable target. Keep a viewer attached until
expiry, then poll Ironic and the matching ConsoleSession. Expect the stream
to close and Ironic to report the console disabled. Enable the console again
and verify a fresh session UID and a working viewer. Confirm the retired
URL cannot attach to the replacement. If the conductor leaves the console
enabled, explicitly disable it before enabling it again.
[Ironic console commands](deployment.md#exercise-the-ironic-api) and
[Upstream stopped-container change](https://github.com/openstack/ironic/commit/a106aaafa0cf179969a0b98f303680bd3d50badd)

## Load and backend adoption

Run `make test-load` to exercise concurrent loopback RFB streams, reconnects,
keyboard pacing and the viewer limit. Confirm that frames remain ordered,
a connection over the limit is refused and the freed slot can be reused.
Compare revisions with the same fixture, dependency versions, and CPU
allocation. Verify the exact input on the target firmware when choosing a
key interval. [Keyboard pacing](profiles/README.md#keyboard-pacing)

Run `make test-backend` to install the example backend in a fresh environment
and check plugin discovery, input and cleanup. [Backend adoption](operator-guide.md#adopt-a-backend)

## Access revocation and operator recovery

| Check on a disposable deployment | Expected behavior |
| --- | --- |
| Remove the viewer's inventory grant while a writable socket is active. Try to reuse the old ticket once the new settings are visible to the gateway. | The stream closes and both reattachment and ticket renewal are denied. Measure from the grant update to closure, including Kubernetes Secret propagation. |
| Temporarily prevent runtime Pod creation with a namespace quota, then restore the quota while the session is eligible to start. | The operator retries the same session and creates a single owned runtime. |
| Run the operator reconciliation tests with `(cd operator && go test ./...)`. Inspect claim and runtime identities via the operator CLI if cleanup stalls during a deployment check. | The operator identifies an owned terminal Pod even when the session lacks its recorded runtime UID. The target stays claimed until cleanup is confirmed. |
| Exercise an ingress or gateway rollback while an independent native session remains open. | Input sent over the original socket still reaches the fixture. After closing the session, the target is available for a new claim. |

[Claim diagnosis and recovery](operator-guide.md#recover-a-claim-when-cleanup-is-uncertain) and
[Upgrade and rollback](deployment.md#upgrade-and-rollback)
