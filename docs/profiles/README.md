<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# Backend profiles

A backend profile identifies the settings tested for a target. Before
enabling a binding, verify the BMC endpoint, TLS name and CA, firmware
revision, runtime image digest, session lifetime, input modes, and proxy
peers. Use a new profile revision when those settings change. The operator
selects the runtime image and configuration when it starts a session.

Set `profileRef` on the operator binding and use the same revision in the
entry point configuration and session request. The binding names the
registered backend image, the approved BMC IPv4 address and KVM path, the
TLS server name if needed, and the permitted duration and input mode. See
the [general example](../examples/site-values.yaml) and
[Ironic example](../examples/ironic-values.yaml).

The AMI backend uses HTTPS and WSS with HTTP Basic authentication. Inside
the authenticated WebSocket, the KVM stream must speak RFB 3.8 with the
RFB security type `None`. Stock noVNC and the native Ironic proxy both use
the runtime's RFB 3.8 frontend.

The OpenBMC backend creates a Redfish session, attaches to KVM, and deletes
the session on close. Verify these operations on the hardware and firmware
you intend to use. [OpenBMC use cases and tests](../openbmc.md)
The plain TCP fixture backend is for a disposable test network.

## Keyboard pacing

Set `keyIntervalMs` on the existing binding in `site.bindings`. The
operator accepts integers from 0 to 1000 ms. The default is 0, which adds
no delay. A value of 750 spaces the runtime's key-down writes 750 ms apart
or longer.
The interval applies to regular and extended key-down events, including
modifiers. Key-up events keep their order and have no separate timer.

For example, edit the matching binding to try 250 ms on a test target.

```yaml
profileRef: ami-250ms
keyIntervalMs: 250
```

Keep the other bindings and fields in the values file. Close the target's
sessions, update the profile in the operator and the corresponding Ironic or
gateway configuration, and deploy the updated values. The next session uses
the new interval.

Use the fastest interval that preserves exact input on the intended firmware.
Test a short burst, modifiers, reconnect, and disconnect while input is queued.
The runtime cancels queued input on disconnect and attempts to release held keys
and mouse buttons. Verify those behaviors on the target firmware.
[Input handling](../operator-guide.md#input-and-recovery-guarantees)
