# Backend profiles

Profiles are site policy. Review the BMC endpoint, TLS name and CA,
firmware revision, backend runtime digest, session lifetime, permitted
input modes and proxy peers before enabling a binding. Treat changes to
those settings as a profile revision. Each new session consumes the
runtime image and configuration selected when the controller starts it.

Set `profileRef` on the operator binding and use the same revision in the
entry point configuration and session request. The binding names the
registered backend image, the approved BMC IPv4 address and KVM path, the
TLS server name if needed, and the permitted duration and input mode. See
the [general example](../examples/site-values.yaml) and
[Ironic example](../examples/ironic-values.yaml).

AMI uses HTTPS/WSS with Basic authentication and requires an approved
RFB 3.8 None-security KVM stream over the authenticated WSS connection.
The stock noVNC and native Ironic paths share the runtime's RFB 3.8
frontend.

The OpenBMC backend exercises Redfish session creation, authenticated
KVM and session deletion in firmware testing. Physical OpenBMC models
need separate profile qualification. See [OpenBMC use cases and verification](../openbmc.md).
The plain TCP fixture backend is for a disposable test network.

## Keyboard pacing

Set `keyIntervalMs` on the existing binding in `site.bindings`. The
operator accepts integers from 0 to 1000 ms. The default is 0, which adds
no delay. A value of 750 spaces the runtime's key-down writes 750 ms apart
or longer.
The runtime applies the interval to regular and extended key-down events,
including modifiers. Key-up events keep their order and have no separate timer.

For example, edit the matching binding to try 250 ms on a test target.

```yaml
profileRef: reviewed-ami-250ms-v2
keyIntervalMs: 250
```

Keep the rest of the binding and the site binding list in the values file.
Drain the target's sessions, update the profile reference in the operator and
the corresponding Ironic or gateway configuration, and deploy the updated
values. A new session reads the interval from its runtime configuration.
The site operator controls this setting at deployment time.

Use the fastest interval that preserves exact input on the intended firmware.
Test a short burst, modifiers, reconnect, and disconnect while input is queued.
The runtime cancels queued input on disconnect and attempts to release held keys
and mouse buttons. Qualify those behaviors against the actual firmware.
[Input handling](../operator-guide.md#input-and-recovery-guarantees)
