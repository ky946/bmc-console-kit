# Backend profiles

Profiles are site policy. Review the BMC endpoint, TLS name and CA,
firmware revision, backend runtime digest, session lifetime, permitted
input modes and proxy peers before enabling a binding. Treat changes to
those settings as a profile revision. Each new session consumes the
runtime image and configuration selected when the controller starts it.

AMI uses HTTPS/WSS with Basic authentication and requires an approved
RFB 3.8 None-security KVM stream over the authenticated WSS connection.
The stock noVNC and native Ironic paths share the runtime's own 3.8
frontend. The optional `keyIntervalMs` site setting bounds the spacing
between key-down events. Leave it at zero unless the exact firmware
qualification shows a need for pacing.

The OpenBMC backend exercises Redfish session creation, authenticated
KVM and session deletion in firmware testing. Physical OpenBMC models
need separate profile qualification. The plain TCP fixture backend is
for a disposable test network.
