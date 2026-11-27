# Host serial consoles

BMC Console Kit exposes the host UART through the site's existing console entry point. An inventory portal can open a binary WebSocket or launch the terminal CLI. An OpenStack user requests a native serial console through Nova. The operator gives each session a private runtime and retains the canonical target claim until upstream cleanup succeeds.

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

Follow the [deployment guide](deployment.md) for the namespace, admission certificate, site signing keys, NetworkPolicy and Helm releases. Install the runtime and gateway built from the same checkout as the operator. Pin the runtime by digest. The runtime image includes ipmitool and GNU stdbuf for SOL. External serial plugins register with the `consolekit.serial.v1` Python entry-point group. Each supplies `open()` and a binary connection implementing `read()`, `send(bytes)` and `close() -> bool`. Return empty bytes for EOF. Propagate a definitely denied open or raise `UncertainOpen` when a remote allocation might survive. The [independent example wheel](examples/backend/pyproject.toml) and `make test-backend` exercise this contract through an actual guest.

Helm installs CRDs on the initial install. Before upgrading, back up the live CRDs and session objects, review the schema diff, then apply the new CRDs explicitly. Kubernetes defaults existing and omitted `consoleType` to `Graphical`. The whole session type is immutable. Upgrade the workload release with Helm. For rollback, close serial sessions and confirm their claims have been released before restoring the previous workload and graphical-only site bindings. Retain the additive CRD schema so objects remain readable. Changing webhook rules with Helm 3.11 can fail when it encounters Kubernetes `matchConditions`. Use a Helm client that understands the cluster's webhook API.

## Inventory and site policy

Use a separate inventory alias for each console type. Subjects are tenant-qualified identifiers issued by the existing portal. The CRD, operator binding, runtime backend contract and target allocation must agree. The paired [Helm values](examples/serial-values.yaml) and [gateway settings](examples/serial-gateway.json) configure one OpenBMC SSH target and an mTLS edge.

The address is the approved route. For an emulated UART or SSH service implemented by Kubernetes pods, set `endpointPeer.podSelector.matchLabels` on the binding. For a different namespace also set `endpointPeer.namespaceSelector.matchLabels["kubernetes.io/metadata.name"]`. Some CNIs exclude Pod IPs from a NetworkPolicy `ipBlock`. The selector restricts the permitted pods, and the runtime still dials the configured address and port.

In the gateway settings Secret add an entry to `targets`. Give it `binding` matching the approved binding, `credentialsDirectory`, `subjects`, `accessModes`, `allocationID`, `grantRevision` and `grantExpiresAt` (a Unix timestamp). The allocation ID identifies one tenancy of this node. Issue a new allocation ID on reassignment. Set `writer` to a single subject for an explicit writer handoff. Otherwise only the creating subject can write. A session opened as read-only stays read-only. A trusted site integration updates this Secret from the authoritative platform. Set the grant expiry to the site's maximum tolerable authorization staleness and renew while valid. Increment the revision on changes to permissions. Both gateway deployments reread the projected file. Kubernetes Secret projection adds propagation time. Use session close for immediate operator-initiated termination, and verify `Closed` before reuse.

Copy the examples, replace their image digests, certificate and site identifiers, and set `grantExpiresAt` from the active allocation. The example uses zero so the initial grant stays disabled until the site provisions it. Set up the signing and gateway TLS Secrets using the [deployment guide](deployment.md#provision-secrets-and-ingress) and [gateway mTLS guide](operator-guide.md#cross-site-gateway-security). Then create the serial settings and SSH credentials Secrets with your edited files.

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

Install the CRDs and admission TLS before this workload command. For an existing installation, merge the serial binding and backend into your current values and retain the active entry points. Use the same source, canonical target, backend and profile in both files. Close the session before changing its physical route or reassigning its alias. The gateway rechecks the binding and grant after the upstream transport opens, then again during the session. The next authorization check closes the viewer if a shortened grant has already expired. Reconnect with a fresh ticket to use a renewed grant.

SSH backends read `username`, `ssh-key` and `known_hosts` from the mounted credential directory. Pin the approved service host key, including its port where required. Use a login restricted by the provider to the host console. A general BMC administrative shell would expose a different terminal. The runtime disables agent forwarding, ambient SSH config and interactive password fallback. WebSocket backends use the configured route directly. Supply the canonical WSS path when the firmware redirects a console alias. Some bmcweb builds expose the host UART at `/console0`. [bmcweb build options](https://github.com/openbmc/bmcweb/blob/master/meson.options)

| Backend | Approved endpoint and credentials | Host controls |
| --- | --- | --- |
| `openbmc-ssh` | Host-console SSH service, pinned host key, scoped user key | Binary input/output, provider controls terminal behavior |
| `openbmc-serial` | Firmware-specific authenticated bmcweb host-console WebSocket path, CA and Redfish username/password. The certificate must cover the approved IP address | Binary messages. Qualify the exact build and route |
| `nico-ssh` | Tenant instance ID as the login, site SSH service, pinned key, tenant-delegated private key | Drops only BMC Console Kit's SSH connection |
| `serial-tcp` | One approved private serial port | Transparent bytes |
| `serial-rfc2217` | Approved rack serial server | Telnet data mode with IAC escaping. The site sets modem lines, baud rate and BREAK policy |
| `serial-ipmi` | RMCP+ UDP 623, approved user/password | ipmitool LANPlus SOL. Uses no serial-byte keepalive and refuses takeover. The default cipher is 17. Select `/cipher/3` only for a qualified site profile requiring that encrypted suite |

For NICo, supply the current tenant-scoped Instance REST response as `instance`, the expected `tenantID`, and its instance UUID as `allocationID`. The binding's endpoint path is `/<instance-uuid>`. BMC Console Kit checks the returned `serialConsoleUrl`, instance ID, tenant and site host before loading the dedicated credential. The site provisions an instance-scoped SSH key through the tenant key group and withdraws the BMC Console Kit grant on key revocation. Keep the tenant user's personal key with the user. Supply an independently delegated key for portal use. A user can still connect directly to the native NICo SSH endpoint under its own policy. [NICo SSH Console](https://docs.nvidia.com/infra-controller/documentation/configuration-day-1/ssh-console-setup-and-access)

## Open and attach

```sh
consolekit-ctl open node-001-serial --console-type Serial --access ReadWrite \
  --idempotency-key recovery-1 --origin https://console.example.org --identity-file site.identity
consolekit-ctl wait SESSION_NAME Ready --origin https://console.example.org --identity-file site.identity
consolekit-ctl attach SESSION_NAME --origin https://console.example.org --identity-file site.identity
consolekit-ctl close SESSION_NAME --origin https://console.example.org --identity-file site.identity
```

The CLI requests a fresh ticket at attach time. Ctrl-] detaches. A portal posts to `/v1/sessions/{name}/ticket` using its existing login, then opens the returned relative `websocketPath` through the same HTTPS origin with a binary WebSocket. Send and receive bytes unchanged. Standard input may include Ctrl-C, carriage return or terminal queries. Read-only attachments drop every input byte at the gateway and runtime. A site must protect the API and viewer inter-site hops with the [gateway mTLS configuration](operator-guide.md#cross-site-gateway-security). One portal login can serve enable, attach and reconnect. The site's TLS client certificate authenticates the edge service. The site's signed credential identifies the human. There is no additional Keycloak registration for BMC Console Kit.

Attach from an interactive POSIX terminal. To capture the exact host bytes, use a file redirect or pipe. When stdout is redirected, the CLI writes its detach status to stderr. Ctrl-] detaches locally and restores the terminal settings. The session remains available until close or expiry. The resulting file contains raw console output and can include credentials or other sensitive data.

```sh
(umask 077 && consolekit-ctl attach "$session" --origin "$origin" \
  --identity-file site.identity >boot.uart)
```

On each authorization check the gateway opens the projected settings file. An unchanged revision reuses its parsed inventory. When the projection switches to a new file, the gateway reads that revision even if the size and modification time match the previous one. Missing, malformed or concurrently modified settings deny authorization. An attached viewer disconnects on its next unsuccessful check. Restore a valid grant and request a fresh ticket to reconnect. Kubernetes projection time and the gateway check interval both count toward the effective revocation delay.

## Observation, handoff and history

One runtime shares one upstream attachment among up to eight viewers. Each viewer has up to 128 KiB of queued output. Writable viewers receive output directly. Buffered viewers use the bounded queue in order. A stalled observer can disconnect without holding up the writer. On clean upstream EOF, responsive viewers receive the remaining queued bytes before closing. The target claim spans serial and graphical allocations in the same authority namespace. A second writer is rejected until the first writer's input task has stopped. To transfer control, change the writer in the grant, increment the revision, and issue fresh tickets for the new roles. Reconnect starts with an empty input queue.

Set a positive `historySeconds` in the operator binding to retain output in runtime memory, up to 3,600 seconds and 128 KiB. Add authorized subjects to `historySubjects` in the matching inventory record. With the viewer service and existing credentials, `GET /serial/history/{name}` returns bytes and `DELETE` purges them. The gateway logs the operation and hashed subject. History ends with the session. Grant removal or reassignment prevents the new allocation from reading the old runtime. Terminal output may include sensitive information. Recording is disabled by default.

## Diagnostics and verification

Use `consolekit-ctl diagnose` for the session UID, phase, claim and runtime identity. For a disposable target, run the following from the runtime's network with its approved settings and credentials.

```sh
consolekit-ctl preflight --config /etc/consolekit/runtime.json \
  --credentials /var/run/consolekit/credentials --probe
```

The probe opens one read-only attachment. Both native Ironic and gateway probes allow the backend up to ten seconds to open, then observe the UART for up to three seconds. `FirstHostByte` means host output reached the probe. `QuietUART` means the channel opened and stayed silent throughout that interval. An early disconnect produces a failed probe. Check `cleanupConfirmed` before retrying. The native readiness acknowledgement stays on the probe's private loopback listener. The UART receives zero input, and ordinary native viewers receive only host bytes.

A failed SSH peer or key produces `SSHPeerUntrusted` or `SSHAuthenticationFailed`. An uncertain upstream open or close holds the claim. Confirm the original runtime has stopped and the upstream attachment is gone before using [operator recovery](operator-guide.md). Capture diagnostic reasons and timestamps without terminal payloads or ticket-bearing URLs.

```sh
make test-unit
make test-crds
make test-serial
make test-backend
make test-firmware-serial FIRMWARE_CREDENTIALS=/path/to/emulator-credentials
```

The direct recovery runner requires Linux, GNU binutils, QEMU x86 and socat. It boots a small recovery guest, connects its COM1 through a PTY and checks the countdown, observation, input and reconnect. The separate OpenBMC gate boots pinned Romulus firmware with QEMU ARM and attaches an x86 recovery guest through its COM1. Its administration console and host UART use separate virtual serial devices. [Serial validation steps](serial-validation.md)


## Enable native OpenStack serial consoles

1. Install the BMC Console Kit wheel in the Ironic conductor's Python environment. Retain the existing entries and append `consolekit-serial` to `enabled_console_interfaces` and either `consolekit-redfish` or `consolekit-ipmi` to `enabled_hardware_types`. These subclasses retain the original hardware type's other interfaces. Apply changes to a disposable node using the cloud's normal Ironic maintenance procedure.
2. Give the conductor ServiceAccount access to the BMC Console Kit namespace. Set `ironic.serviceAccountName` and `ironic.serviceAccountNamespace` in the chart. Set matching `serviceAccount` and `serviceAccountNamespace` in the site entry point. Its `proxyPeers` must select the Nova serial proxy pods and their namespace. The native runtime exposes raw TCP to these trusted pods.
3. Mount the JSON file named by `CONSOLEKIT_IRONIC_CONFIG` in the conductor. Its top-level fields are `namespace`, `entryPointRef`, `deploymentID`, `conductor` and `serialNodes`. Key `serialNodes` by Ironic node UUID. Copy the node's approved operator binding and add `credentialsDirectory`. Use `sourceRef.kind: ironic`, `sourceRef.resourceID: <node-uuid>`, `consoleType: Serial`, `historySeconds: 0` and a serial backend. Native access defaults to read-only. Set `readOnly: false` explicitly for a writable recovery console.
4. Configure the cloud's existing `nova-serialproxy` with the site's public WSS URL. Enable Nova `[serial_console] enabled` and set `base_url` on the Ironic compute service. Allow the proxy to resolve and reach the UID-specific runtime Service on port 5901. When the compute driver resets an active console during acquisition, install the same wheel in that Nova compute environment and set `[DEFAULT] compute_driver = bmc_console_kit.integrations.nova_serial.ConsoleKitIronicDriver`. Roll the selected compute service. The adapter delegates other console interfaces to Nova's original Ironic driver.
5. An operator can enable and inspect the console with `openstack baremetal node console enable NODE` and `openstack baremetal node console show NODE`. The reported private endpoint is for a trusted proxy. A tenant uses `openstack console url show --serial SERVER` through the existing Keystone login. Send the short-lived URL directly to the user's serial viewer and keep it out of logs.
6. Disable a native console with `openstack baremetal node console disable NODE`. Wait for the original ConsoleSession UID to reach `Closed` with confirmed cleanup before reassigning the node. If the runtime expires while Ironic still records the console as enabled, disable it before requesting a fresh tenant URL. Repeated lookups of a healthy enabled session preserve the existing connection.

The native data path uses Nova's token validation. The inventory edge uses BMC Console Kit tickets and gateway mTLS. When a native proxy and its runtime span sites, provide a private authenticated tunnel or a separately verified service-mesh route for that TCP hop. Exercise the deployed compute, conductor and proxy together using the [native validation steps](serial-validation.md#gateway-and-native-access).

## Repeat the hardware-free transport tests

- `make test-serial` exercises an actual x86 boot guest through its virtual COM1.
- `make test-firmware-serial FIRMWARE_CREDENTIALS=/path/to/test-login` boots a disposable copy of the SHA-256-pinned Romulus image. Use QEMU ARM and x86 10.0.13, plus GNU binutils, curl and the project's locked dependencies. Provide a directory with files named `username` and `password` holding the emulator console login without trailing newlines. The runner creates ephemeral SSH keys, pins the guest host key from its separate administration UART, and uses a forced host-console command. For another firmware profile identify the board's host UART and host-console daemon, configure a console-only account, and repeat output, input, observer, expiry and reconnect assertions on a disposable snapshot.
- `make test-serial-rack` checks all 256 byte values against the independent pySerial RFC 2217 server and then reconnects.
- `make test-rfc2217-load` measures decoder CPU and verifies a sequenced text and binary stream over a loopback TCP connection. [Rack serial benchmark](serial-validation.md#rack-serial-receive-performance)
- `make test-serial-sol` runs the SOL path with OpenIPMI's `ipmi_sim`, ipmitool and a raw pseudo-terminal. The simulator binds an ephemeral loopback UDP port. The runner selects a supported encrypted suite, verifies literal escape and control bytes, refuses a competing client and reopens after teardown.
- `make test-serial-load` measures serial input/echo round trips, host-output throughput, slow observer eviction and reconnect with cleanup. The benchmark uses one writer and then eight concurrent disposable runtimes, checks block sequence and records process CPU and memory. It runs entirely on loopback. [Run the performance tests](serial-validation.md#performance)
- `python -m tests.site_console --help` describes the two-mode site smoke test. Provide the edge's CA, client certificate, key, an existing site-issued identity file and two disposable targets (a graphical RFB fixture and a serial fixture emitting `UART ready`). It opens both using the same portal cookie, checks the stock graphical viewer and serial bytes, obtains new attach tickets, and closes each session.
