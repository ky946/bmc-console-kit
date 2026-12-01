# Validate graphical consoles

Use a disposable target with a known screen and an input observer. Run
`make test-unit` from the repository root. Use the checks below for the
interfaces your deployment exposes.

## Browser and firmware

1. Start the [Compose fixture](firmware.md#fixture-smoke-test) and open the
   stock noVNC viewer. Check the first framebuffer against the fixture and
   send the test string once. Reconnect and check the target's text for
   missing or repeated input.
2. Open a read-only session. Confirm the screen updates while keyboard and
   pointer input leave the target unchanged.
3. Run the [OpenBMC reference test](firmware.md#required-openbmc-reference-test)
   to exercise TLS trust, Redfish login, KVM and logout against firmware.
   For another firmware build, follow the [firmware profile procedure](firmware.md#other-firmware).
   Check pre-OS display, input and disconnect on the intended hardware
   whenever those behaviors depend on the host's video or input devices.

## Kubernetes and Ironic

Install the charts on a disposable cluster. Follow the
[installation checks](deployment.md#verify-the-installation) to verify
admission, target ownership, the proxy route and cleanup. Test both
`External` and `Managed` modes if you offer both. Use a viewer URL issued by
Ironic or the deployment's Horizon panel and open it through the configured
ingress. Check a visible screen change through the original browser socket
before and after a proxy rollout.

## Ironic expiry compatibility

Automatic retirement of an enabled console after the runtime expires
requires a conductor that checks the provider's `is_stopped()` hook.
Set a short lifetime on a disposable target. Keep a viewer attached until
expiry, then poll Ironic and the matching ConsoleSession. Expect the stream
to close and Ironic to report the console disabled. Enable the console again
and verify a fresh session UID and a working viewer. Confirm the retired
URL cannot attach to the replacement. If the conductor leaves the console
enabled, explicitly disable it before enabling it again.
[Ironic console commands](deployment.md#exercise-the-ironic-api) ·
[Upstream stopped-container change](https://github.com/openstack/ironic/commit/a106aaafa0cf179969a0b98f303680bd3d50badd)

## Load and backend adoption

Run `make test-load` to exercise concurrent loopback RFB streams, reconnects,
keyboard pacing and the viewer limit. Confirm that frames remain ordered,
a connection over the limit is refused and the freed slot can be reused.
Compare revisions with the same fixture, dependency versions and CPU allocation.
Check the exact input on the target firmware when choosing a
[key interval](profiles/README.md#keyboard-pacing).

Run `make test-backend` to install the example backend in a fresh environment
and check plugin discovery, input and cleanup. [Backend adoption](operator-guide.md#adopt-a-backend)

## Access revocation and operator recovery

| Check on a disposable deployment | Expected behavior |
| --- | --- |
| Remove the viewer's inventory grant while a writable socket is active. Try to reuse the old ticket once the new settings are visible to the gateway. | The stream closes and both reattachment and ticket renewal are denied. Measure from the grant update to closure, including Kubernetes Secret propagation. |
| Temporarily prevent runtime Pod creation with a namespace quota, then restore the quota while the session is eligible to start. | The operator retries the same session and creates a single owned runtime. |
| Run the operator reconciliation tests with `(cd operator && go test ./...)`. Inspect claim and runtime identities via the operator CLI if cleanup stalls during a deployment check. | The operator identifies an owned terminal Pod even when the session lacks its recorded runtime UID. The target stays claimed until cleanup is confirmed. |
| Exercise an ingress or gateway rollback while an independent native session remains open. | Input sent over the original socket still reaches the fixture. After closing the session, the target is available for a new claim. |

[Claim diagnosis and recovery](operator-guide.md#recover-a-claim-when-cleanup-is-uncertain) ·
[Upgrade and rollback](deployment.md#upgrade-and-rollback)
