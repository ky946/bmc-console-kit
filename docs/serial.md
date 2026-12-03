<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# Host serial consoles

Choose inventory access for the terminal CLI or a site portal. Choose native
OpenStack access for a serial URL issued by Nova. Both connect to the host's
serial port (UART). The operator starts a private runtime for the session and
holds the target claim until cleanup succeeds.

```text
Inventory CLI or portal                   Horizon / OpenStack client
   | existing site login                     | scoped Keystone token
   | HTTPS API + WSS /serial                 v
   |                                  Nova API + Ironic compute
   |                                         | enable / get
   v                                         v
API and viewer gateways                 Ironic consolekit-serial
   |                 \                       |
   | attach ticket    +---- ConsoleSession --+   native console URL
   |                             |                       |
   |                             v                       v
   |                     BMC Console Kit operator       Nova serialproxy
   |                             |                       |
   +-- serial-gateway-v1 --> private runtime <-- raw TCP-+
                                  |
                       site-approved serial backend
                                  |
                         host UART of allocated node
```

## Install or upgrade

Install the CRDs and configure admission TLS before installing the workload.
Build the operator, runtime, and gateway from the same checkout. Pin the
runtime by image digest. The runtime includes ipmitool and GNU stdbuf for
IPMI Serial over LAN (SOL). [Kubernetes deployment](deployment.md)

Before upgrading, back up the CRDs and session objects. Review and apply CRD
schema changes explicitly before upgrading the workload with Helm.
`spec.consoleType` is immutable and defaults to `Graphical` when omitted.
For rollback, close serial sessions and confirm the claims are released.
Restore the previous workload and bindings while keeping the compatible
additive CRD schema. [Upgrade and rollback](deployment.md#upgrade-and-rollback)
[Serial plugin contract](../contracts/README.md#host-serial-plugins-and-producers)

## Inventory and site policy

The examples configure an OpenBMC SSH target and an edge that uses mutual TLS
(mTLS). Use a distinct inventory alias for each console type. Keep the binding
in the gateway settings consistent with the Helm values.

- For a target running in a Pod, set `endpointPeer.podSelector` in the
  binding. Add `endpointPeer.namespaceSelector` for a target in a different
  namespace. Some network plugins exclude Pod IPs from a NetworkPolicy
  `ipBlock`. The runtime still connects to the configured address and port.
- In the gateway's `targets` entry, set `binding`, `credentialsDirectory`,
  `subjects`, and `accessModes`. Use tenant-qualified subjects from the
  existing site login.
- Set `allocationID` to the current allocation and use a new value when the
  node is reassigned. Set `grantExpiresAt` to a Unix timestamp and renew it
  while the grant is valid. The example uses zero so access starts disabled.
  Update `grantRevision` when permissions change. Set `writer` to transfer
  input to another subject. With no `writer` field, only the session owner
  can write. A read-only session stays read-only.

Copy the examples and replace their placeholders. Create the signing key
Secret and, if mTLS is enabled, the gateway TLS Secret first. Use the Secret
names in your copied Helm values. Then create the settings and SSH credential
Secrets and install the workload. [Serial Helm values](examples/serial-values.yaml)
and [gateway settings](examples/serial-gateway.json)
[Signing keys](deployment.md#provision-secrets-and-ingress) and
[gateway mTLS setup](operator-guide.md#cross-site-gateway-security)

```sh
namespace=consolekit
kubectl -n "$namespace" create secret generic consolekit-serial-settings \
  --from-file=gateway.json=serial-gateway.local.json
kubectl -n "$namespace" create secret generic consolekit-serial-credentials \
  --from-file=username=/path/to/console-login/username \
  --from-file=ssh-key=/path/to/console-login/ssh-key \
  --from-file=known_hosts=/path/to/console-login/known_hosts
helm upgrade --install consolekit ./chart/bmc-console-kit \
  --namespace "$namespace" -f serial-values.local.yaml --wait --timeout 3m
```

For an existing installation, merge the serial binding and backend into
the active values and keep the other entry points. Close the session before
changing its endpoint or reassigning its alias.

SSH backends read `username`, `ssh-key`, and `known_hosts` from the
credentials directory. Pin the host key for the approved endpoint and port.
Use a login restricted by the provider to the host console. The runtime
disables agent forwarding, local SSH configuration, and password fallback.
For a WebSocket backend, configure the final WSS path directly. Some
`bmcweb` builds expose the host UART at `/console0`.
[bmcweb build options](https://github.com/openbmc/bmcweb/blob/master/meson.options)

| Backend | Approved endpoint and credentials | Host controls |
| --- | --- | --- |
| `openbmc-ssh` | Host-console SSH service, pinned host key, scoped user key | Binary input/output, provider controls terminal behavior |
| `openbmc-serial` | The firmware's `bmcweb` host-console WebSocket path, CA, and Redfish login. The certificate must cover the approved IP address | Binary messages. Verify the exact build and route |
| `nico-ssh` | Tenant instance ID as the login, site SSH service, pinned key, tenant-delegated private key | Drops only BMC Console Kit's SSH connection |
| `serial-tcp` | One approved private serial port | Transparent bytes |
| `serial-rfc2217` | Approved rack serial server | Telnet data mode with IAC escaping. The site sets modem lines, baud rate and BREAK policy |
| `serial-ipmi` | RMCP+ on UDP 623, SOL account and password | ipmitool LANPlus SOL refuses takeover and sends no serial-byte keepalive. Cipher suite 17 is the default. Use `/cipher/3` only for a tested profile that requires it |

For NICo, set `instance` to the tenant-scoped Instance API response. Set
`tenantID` to the expected tenant and `allocationID` to the instance UUID. Use
`/<instance-uuid>` as the binding's endpoint path. BMC Console Kit checks the
returned `serialConsoleUrl`, instance ID, tenant, and site host before loading
the credential. The site provisions a delegated, instance-scoped SSH key
through the tenant key group. Withdraw the gateway grant when the key is
revoked. The user keeps their own key for direct SSH under the provider's
policy. [NICo SSH console](https://docs.nvidia.com/infra-controller/documentation/configuration-day-1/ssh-console-setup-and-access)

## Open and attach

From an interactive POSIX terminal, open the session and copy the returned
name into `session`. The identity file contains the short-lived credential
from your site login. Use a new idempotency key for a new session and reuse
it when retrying the same request.

```sh
origin=https://console.example.org
identity_file=/path/to/restricted/identity
request_key=$(openssl rand -hex 16)
consolekit-ctl open node-001-serial --console-type Serial --access ReadWrite \
  --idempotency-key "$request_key" --origin "$origin" --identity-file "$identity_file"

session=REPLACE_WITH_SESSION_NAME
consolekit-ctl wait "$session" Ready --origin "$origin" --identity-file "$identity_file"
consolekit-ctl attach "$session" --origin "$origin" --identity-file "$identity_file"
```

Press Ctrl+] to detach and restore the terminal settings. Detaching leaves the
session open until you close it or it expires. To save the raw host bytes to
a restricted file, redirect standard output. The CLI sends detach status to
standard error. Treat captured output as sensitive.

```sh
(umask 077 && consolekit-ctl attach "$session" --origin "$origin" \
  --identity-file "$identity_file" >boot.uart)
```

When you're finished, close the session and wait for `Closed`.

```sh
consolekit-ctl close "$session" --origin "$origin" --identity-file "$identity_file"
consolekit-ctl wait "$session" Closed --origin "$origin" --identity-file "$identity_file"
```

A portal requests a ticket with `POST /v1/sessions/{name}/ticket` and opens
the returned `websocketPath` with a same-origin binary WebSocket. Send and
receive bytes unchanged. The gateway and runtime discard all input from a
read-only viewer. Use mTLS for the API and viewer when they span sites.
[Cross-site access](cross-site-access.md)

The gateway rechecks the binding and grant after opening the transport and
throughout the session. Missing, invalid, or expired grants deny access and
close attached viewers. Changes take effect after Kubernetes projects the
new settings and the gateway checks them. Use close for operator-initiated
termination and wait for `Closed` before reassigning the target. Restore a
valid grant and obtain a fresh ticket to reconnect.

## Observation, handoff and history

Each runtime shares one upstream attachment among up to eight viewers. Each
viewer has up to 128 KiB of queued output. A stalled observer can disconnect
while the writer continues. On clean EOF, responsive viewers get their
remaining output before disconnecting.

To hand off input, change `writer` in the grant, increment `grantRevision`,
and issue fresh tickets. The runtime admits the new writer after the prior
writer's input task stops. Reconnect starts with an empty input queue. Serial
and graphical aliases share the target claim in the same namespace.

Set a positive `historySeconds` in the binding to retain up to 3600 seconds
and 128 KiB of output in memory. Set `historySubjects` in the inventory to
authorize access. Use `GET /serial/history/{name}` to read the bytes or
`DELETE` on the same path to purge them. The gateway logs the operation and
hashed subject. History ends with the session, and a new allocation cannot
read the previous allocation's history. Retention is disabled by default.

## Diagnostics and verification

Use `consolekit-ctl diagnose` for the session UID, phase, claim, and runtime
identity. To check a test target, run preflight from the runtime's network
with the target's settings and credentials.

```sh
consolekit-ctl preflight --config /etc/consolekit/runtime.json \
  --credentials /var/run/consolekit/credentials --probe
```

The probe opens one read-only attachment without writing to the UART. It
allows up to ten seconds for the backend to open, then observes the UART
for up to three seconds. `FirstHostByte` means output reached the probe.
`QuietUART` means the channel opened and stayed silent. An early disconnect
fails the probe. Check `cleanupConfirmed` before retrying. The probe's native
acknowledgement travels over a private loopback listener, separate from
normal host output.

A failed SSH peer or key produces `SSHPeerUntrusted` or
`SSHAuthenticationFailed`. An uncertain upstream open or close keeps the
target claimed. Verify that the original runtime and upstream attachment
have stopped before recovering the claim. Report reason codes without
terminal content or session URLs. [Operator recovery](operator-guide.md#recover-a-claim-when-cleanup-is-uncertain)

## Enable native OpenStack serial consoles

1. Install the BMC Console Kit wheel with the Kubernetes extra in Ironic's
   Python environment. Append `consolekit-serial` to
   `enabled_console_interfaces` and the appropriate hardware type,
   `consolekit-redfish` or `consolekit-ipmi`, to `enabled_hardware_types`.
   Keep the existing entries. Apply the new interface to a test node.
2. Set the chart's `ironic.serviceAccountName` and
   `ironic.serviceAccountNamespace`. Set the matching fields in the site
   entry point. Select the Nova serial proxy Pods and namespace with
   `proxyPeers`. The runtime exposes raw TCP to those Pods on port 5901.
3. Set `CONSOLEKIT_IRONIC_CONFIG` to the path of the mounted conductor JSON.
   Set `namespace`, `entryPointRef`, `deploymentID`, and `conductor`. Under
   `serialNodes`, key each entry by Ironic node UUID. Copy the operator
   binding and add `credentialsDirectory`. Use `sourceRef.kind: ironic`, the
   node UUID for `sourceRef.resourceID`, `consoleType: Serial`,
   `historySeconds: 0`, and a serial backend. Set `readOnly: false` only for
   a profile that should allow input.
4. Enable Nova's `[serial_console] enabled` and set `base_url` on the
   Ironic compute service to the public WSS URL of the existing
   `nova-serialproxy`. The proxy must resolve and reach the runtime Service.
   If acquiring a new URL resets an active session, install the toolkit
   wheel in that compute environment and set
   `[DEFAULT] compute_driver = bmc_console_kit.integrations.nova_serial.ConsoleKitIronicDriver`.
   Roll the selected compute service.

Use the OpenStack CLI with `python-ironicclient` and credentials authorized
for the test node. Replace the example identifiers before running the
commands.

```sh
node=REPLACE_WITH_NODE_NAME_OR_UUID
openstack baremetal node console enable "$node"
openstack baremetal node console show "$node"
```

The Ironic endpoint is private to the proxy. A tenant with an authenticated
OpenStack session can get a browser or client URL through Nova.

```sh
server=REPLACE_WITH_SERVER_NAME_OR_ID
openstack console url show --serial "$server"
```

Keep the short-lived URL out of logs. To stop the session, run
`openstack baremetal node console disable "$node"` and wait for its
`ConsoleSession` to reach `Closed` before reassigning the node. If Ironic
still reports an enabled console after runtime expiry, disable it before
requesting a fresh URL. Repeated lookups of a healthy session preserve its
connection.

Nova validates native console tokens. Protect a cross-site hop from the
native proxy to the runtime with a private authenticated tunnel or a
verified service-mesh route. [Native and gateway validation](serial-validation.md#gateway-and-native-access)

## Repeat the hardware-free transport tests

Use the serial validation guide for the QEMU recovery guest, OpenBMC
firmware, SOL simulator, RFC 2217, and loopback load tools.
[Transport checks](serial-validation.md#transport-checks)
