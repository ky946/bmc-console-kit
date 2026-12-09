<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# Deploy BMC Console Kit on Kubernetes

Use Kubernetes 1.32 or newer, a network plugin that enforces NetworkPolicy,
Helm 3.16.4 or a compatible newer Helm 3 client, and a compatible `kubectl`.
Use an administrative context for the intended cluster. For the first install,
choose a disposable namespace and one BMC or emulator set aside for testing.
To try the browser and runtime on a workstation, use the Compose fixture.
[Local quickstart](firmware.md#fixture-smoke-test)

## Prepare the namespace and values

Choose an entry point and copy its example into an ignored local file.

| Entry point | Start from | Site inputs |
| --- | --- | --- |
| General BMC API and stock noVNC | [General Helm values](examples/site-values.yaml) and [gateway config](examples/gateway.json) | An HTTPS route, site login, BMC credentials, and a trusted BMC certificate. |
| Inventory host serial | [Serial Helm values](examples/serial-values.yaml) and [serial gateway config](examples/serial-gateway.json) | An authorized allocation, a current grant and credentials for the selected serial transport. [Serial setup](serial.md#inventory-and-site-policy) |
| Native Ironic | [Ironic Helm values](examples/ironic-values.yaml) and [conductor config](examples/ironic.json) | A conductor and an upstream ironic-novncproxy route, an approved node with Redfish driver data, and a trusted BMC certificate. |

Set `namespace` to the namespace for the workload release and confirm the
current Kubernetes context. Keep all entry points for a physical BMC in that
same namespace so they share one target claim. An Ironic conductor can remain
in its own namespace and use its existing ServiceAccount.

```sh
namespace=consolekit
kubectl config current-context
kubectl get namespace "$namespace" >/dev/null || kubectl create namespace "$namespace"
```

1. [Build the images](development.md#build-images). Set `operator.image`,
   each `site.backends.<name>.image`, and `general.image` when enabled to
   the corresponding registry digest. Ensure the cluster can pull them.
   For per-session CPU and memory settings, see
   [Configure runtime resources](operator-guide.md#configure-runtime-resources).
2. Set the binding's source, target, backend profile, and maximum duration.
   Reuse the same `targetRef` for aliases of the same BMC. Set `proxyPeers`
   to match the proxy or gateway Pod that connects to the session Service.
   If the BMC endpoint runs in a Pod, use `endpointPeer.podSelector` to
   allow runtime egress to it. For either peer in another namespace, put
   `namespaceSelector` and `podSelector` on the same peer entry. Keep the
   endpoint address and port in the binding.
3. Issue a serving certificate with the DNS SAN
   `consolekit-admission.<namespace>.svc`. Set `operator.admission.tlsSecretName`
   and the base64-encoded issuing CA bundle in `operator.admission.caBundle`.
   The [Helm chart](../chart/bmc-console-kit/templates/operator.yaml) mounts the
   Secret's `tls.crt` and `tls.key` and configures a fail-closed webhook for
   the namespace. Keep the CA bundle in sync when rotating the cert.
4. Prepare the [general API](#general-consoles) or [Ironic](#ironic-consoles)
   inputs before enabling that path.

For a site-issued serving certificate and CA bundle, use these commands.
The certificate file may include any intermediate chain needed by clients.

```sh
cert_dir=/path/to/admission-certificates
kubectl -n "$namespace" create secret tls consolekit-admission-tls \
  --cert="$cert_dir/tls.crt" --key="$cert_dir/tls.key"
openssl base64 -A -in "$cert_dir/ca.crt"
```

Use the last command's value as `operator.admission.caBundle`. Keep private keys
and credentials outside the checkout.

## Install the charts

Install the CRD release once per cluster. Install one workload release per
namespace. Use the edited values file from the previous step.
The workload webhook uses `matchConditions`. Some older Helm 3 versions
fail to patch that field when adding a producer. Use the Helm version
specified above for upgrades and rollbacks.

```sh
values=site.local.yaml
helm upgrade --install consolekit-crds ./chart/bmc-console-kit-crds \
  --namespace "$namespace"
kubectl wait --for=condition=Established --timeout=60s \
  crd/consolesessions.consolekit.io crd/ironicconsoleproxies.consolekit.io

helm upgrade --install consolekit ./chart/bmc-console-kit \
  --namespace "$namespace" -f "$values" --wait --timeout 3m
kubectl -n "$namespace" rollout status deployment/consolekit-operator --timeout=90s
kubectl -n "$namespace" get consolesessions,ironicconsoleproxies
```

## General consoles

### Provision Secrets and ingress

Copy `examples/gateway.json` from the docs directory to `gateway.local.json`
and edit the namespace, exact HTTPS origin and target mapping. Match each
`binding` to `site.bindings` in Helm and list the site's authorized subjects
and permitted access modes. The chart mounts one inventory Secret as files
at `/var/run/consolekit/inventory`. Start with a single target and its
credentials as shown in the example.

Use these Secret keys and names with the example values. Create two
independent random signing keys of at least 32 bytes. The BMC directory
contains `username`, `password` and `ca.crt`. Write the username and password
without line endings.

For a new test deployment, generate the keys in a fresh, restricted
directory with `openssl rand -out identity-key 32` and
`openssl rand -out ticket-key 32`. Keep the key files protected and retain
them for the matching login integration.

```sh
signing_dir=/path/to/restricted/signing-keys
bmc_dir=/path/to/restricted/bmc-credentials

kubectl -n "$namespace" create secret generic consolekit-signing-keys \
  --from-file=identity-key="$signing_dir/identity-key" \
  --from-file=ticket-key="$signing_dir/ticket-key"
kubectl -n "$namespace" create secret generic consolekit-inventory-settings \
  --from-file=gateway.json=gateway.local.json
kubectl -n "$namespace" create secret generic consolekit-inventory-credentials \
  --from-file=username="$bmc_dir/username" \
  --from-file=password="$bmc_dir/password" \
  --from-file=ca.crt="$bmc_dir/ca.crt"
```

Run the [chart install](#install-the-charts) with `general.enabled: true`.
The API and viewer reread the projected inventory for authorization. A change
to `targets` takes effect once kubelet projects the new Secret into each Pod.
Roll both Deployments for startup settings such as signing keys or origin.
Configure one HTTPS origin and route it to the two Services on port 8080.

| Route | Service |
| --- | --- |
| `/v1/` | `consolekit-api` |
| `/websockify`, `/vnc.html` and the noVNC assets | `consolekit-viewer` |
| `/serial` (WebSocket) and `/serial/history/{name}` (HTTP GET and DELETE for serial history) | `consolekit-viewer` |

Preserve the browser Origin and WebSocket upgrade and omit URL query strings
from ingress logs. Graphical sessions bind to the inventory target ID used to
open them. Removing that target, the owner’s grant, or the granted access mode
denies new tickets and disconnects an attached viewer on the next authorization
check (every two seconds after the gateway sees the updated inventory).
During upgrade, close existing graphical inventory sessions and reopen with
a fresh idempotency key. Older sessions lack the immutable target annotation
needed to authorize viewing. Their owners can still request closure.
Use [cross-site mutual TLS](operator-guide.md#cross-site-gateway-security) when the site
edge and BMC Console Kit are on different networks.

### Integrate site identity

The site login component verifies the user and issues a short-lived
credential with `sub`, Unix `exp`, and `aud: consolekit-browser-v1`. Use the
[signing format](../bmc_console_kit/gateway/auth.py) as the reference. The
credential consists of the unpadded base64url JSON payload, a period, and
the unpadded base64url HMAC-SHA256 of the encoded payload. The site login
component uses the identity signing key. The separate ticket key stays within
BMC Console Kit.

Set the credential as a `Secure`, `HttpOnly`, `SameSite=Strict`
`__Host-consolekit` cookie with `Path=/` and no Domain attribute. The API
also accepts the identity credential in the Bearer header. For browser
attach, the gateway uses the same-origin cookie to verify the viewer's
identity.

### Exercise the API

Use the example `node-001` target or substitute the approved test target.
Put one `Authorization: Bearer <credential>` header in a protected file.
Use a credential issued by the site login component. Reuse the idempotency
key when retrying the same open request and generate a new key for each
independent request.

```sh
origin=https://console.example.org
identity_header=/path/to/restricted/identity-header
request_key="console-smoke-$(openssl rand -hex 16)"

# Requires jq to read the returned Kubernetes session name.
session=$(
  curl --fail --silent --show-error --header @"$identity_header" \
    --header "Idempotency-Key: $request_key" --header 'Content-Type: application/json' \
    --data '{"target":"node-001","accessMode":"ReadOnly","durationSeconds":120}' \
    "$origin/v1/sessions" | jq -er .name
)
curl --fail --silent --show-error --header @"$identity_header" \
  "$origin/v1/sessions/$session"
```

The open request returns HTTP 202. Poll the status endpoint until `phase`
is `Ready`, then request a viewer link. Append the returned `viewerURL`
path to `origin` and open it in the browser signed in as the same user.
Attach tickets expire within 45 seconds, or sooner if the credential or
session expires.

```sh
curl --fail --silent --show-error --header @"$identity_header" \
  --request POST "$origin/v1/sessions/$session/ticket"
```

After verifying the picture and the selected input mode, request close and
poll status until `Closed`. Use the same authenticated actor throughout.

```sh
curl --fail --silent --show-error --header @"$identity_header" \
  --request DELETE "$origin/v1/sessions/$session"
curl --fail --silent --show-error --header @"$identity_header" \
  "$origin/v1/sessions/$session"
```

## Ironic consoles

### Prepare the conductor

1. Build a wheel with `uv build --wheel`. During the conductor image build,
   install the wheel with its Kubernetes extra into the Python environment
   that runs `ironic-conductor`. For example, if the wheel is staged at
   `/tmp/bmc_console_kit-0.1.0-py3-none-any.whl`, use
   `python -m pip install '/tmp/bmc_console_kit-0.1.0-py3-none-any.whl[kubernetes]'`.
   Use the wheel name printed by your build and rebuild the conductor image
   using your site's normal process.
2. Copy the [conductor config](examples/ironic.json) and mount it at
   `/etc/consolekit/ironic.json`. Set `namespace` to the release namespace,
   `conductor` to the configured Ironic host, and `deploymentID` to the
   operator binding's `sourceRef.deploymentID`. Each `nodes` key is the
   Ironic node UUID and each value mirrors its reviewed binding. Add a
   `caDirectory` in the conductor containing `ca.crt` for that BMC. Ironic
   provides the username and password from Redfish driver information.
3. Set `ironic.serviceAccountName` and `site.entryPoints.ironic.serviceAccount`
   to the conductor's existing ServiceAccount. If it runs outside the release
   namespace, set `ironic.serviceAccountNamespace` and
   `site.entryPoints.ironic.serviceAccountNamespace` to the conductor's
   namespace. The chart grants permissions in the release namespace. Install
   it before switching the provider.
4. Verify the test node uses the `redfish-graphical` console interface, set
   the conductor config below, and roll out the conductor through the site's
   usual deployment mechanism. Keep the previous provider value and image
   for rollback. [Ironic graphical console configuration](https://docs.openstack.org/ironic/2026.2/admin/console.html#node-graphical-console)

```ini
[vnc]
enabled = true
container_provider = consolekit
```

For automatic expiry, use an Ironic conductor that checks the provider's
`is_stopped()` hook. If Ironic still reports the console enabled after its
runtime stops, disable it before requesting a fresh viewer URL.
[Verify expiry and reopen](verification.md#ironic-expiry-compatibility)

### Connect the proxy

Use the site's configured upstream proxy and noVNC URL. The `IronicConsoleProxy`
resource can observe its Service in `External` mode. Configure Ironic
`[vnc] public_url` with the HTTPS stock viewer URL reachable from the
browser, including the viewer HTML path. A Kubernetes Service DNS name is
suitable only for clients that can resolve and reach it. Horizon uses the
logged-in project's Ironic permissions. Test with a node the project is
authorized to see.

```yaml
apiVersion: consolekit.io/v1alpha1
kind: IronicConsoleProxy
metadata:
  name: ironic-novnc
spec:
  mode: External
  serviceName: ironic-novncproxy
  port: 6080
```

Save the edited resource as `proxy.local.yaml` and apply it with
`kubectl -n "$namespace" apply -f proxy.local.yaml`. The Service name and port
must match the deployed proxy. `ServiceConfigured` with `ready: Unknown`
means the Service exposes the requested port over TCP. Exercise the actual viewer route to
confirm that it works.

For `Managed` mode, use a Service name dedicated to this CR and add `image`,
an upstream proxy image pinned by digest, and `configSecretName`, an existing
site-owned Secret containing `ironic.conf`. The operator creates the Service
and Deployment. Supply the upstream proxy settings, including Keystone,
RPC, TLS and the listening port, through that configuration file. Match the
`proxyPeers` selector to the managed Pod label
`consolekit.io/proxy: <proxy CR name>`. Confirm `ProxyListenerReady` and
test the browser route. The CRD treats the mode and Service name as immutable.

The Managed image must include the `ironic-novncproxy` executable and the
stock noVNC web assets. Put the assets at the path configured for the Ironic
proxy, which defaults to `/usr/share/novnc`. Verify that the configured
listener serves the viewer page before testing a console URL issued by Ironic.

At INFO level, the upstream proxy can log the WebSocket URL and its token.
For both proxy modes, append `ironic.console.websocketproxy=WARNING` to
`[DEFAULT] default_log_levels`, or set the logger level in the site's logging
configuration. Preserve the other logger settings. Omit query strings from
ingress access logs or disable access logging on the console route. Test a
valid attach and a retired link. Check each log layer for the test token
without printing it.

When rotating the managed configuration, watch the CR's `status.observedGeneration`
and `status.ready`. The new generation reaches `ProxyListenerReady` once the
Deployment controller has observed its current spec and its sole replica is
updated and available. An old pod may continue to serve during the rollout.

To verify recovery from a missing Secret, start with a working managed proxy
in a disposable namespace. Set `proxy` to the resource name and `replacement`
to an unused Secret name in that namespace.

```sh
proxy=ironic-novnc
replacement=consolekit-proxy-replacement
kubectl -n "$namespace" patch ironicconsoleproxy "$proxy" --type merge \
  -p "{\"spec\":{\"configSecretName\":\"$replacement\"}}"
kubectl -n "$namespace" wait "ironicconsoleproxy/$proxy" \
  --for=jsonpath='{.status.reason}'=WaitingForProxy --timeout=3m
kubectl -n "$namespace" get ironicconsoleproxy "$proxy"
```

Check that `status.observedGeneration` equals `metadata.generation` and the
CR reports `ready: "False"` with `WaitingForProxy`. Then create the missing
Secret from an approved **test** configuration.

```sh
kubectl -n "$namespace" create secret generic "$replacement" \
  --from-file=ironic.conf=./test-ironic.conf
kubectl -n "$namespace" wait "ironicconsoleproxy/$proxy" \
  --for=jsonpath='{.status.reason}'=ProxyListenerReady --timeout=3m
```

Confirm the current generation reports ready and fetch `/vnc.html` through the
proxy. To verify authenticated console traffic, continue with the Ironic API
and viewer steps below.

### Exercise the Ironic API

Use the OpenStack CLI with `python-ironicclient`, credentials authorized to
manage the console, and a dedicated test node. Enable the console and repeat
`openstack baremetal node console show` until it returns a viewer URL.

```sh
node=00000000-0000-4000-8000-000000000001
openstack baremetal node console enable "$node"
openstack baremetal node console show "$node"
```

Open that URL using the normal operator network. After verifying the
picture and input mode, disable and poll for confirmation.

```sh
openstack baremetal node console disable "$node"
openstack baremetal node console show "$node"
```

Check that the stream disconnects and the matching ConsoleSession reaches
`Closed`. Enable once more and compare the session UID. Use a short runtime
lifetime on a disposable target to exercise independent expiry and reopen.

## Verify the installation

```sh
kubectl -n "$namespace" get deployments,services
kubectl -n "$namespace" get consolesessions,ironicconsoleproxies
kubectl -n "$namespace" logs deployment/consolekit-operator --tail=80
```

- Run the smoke test for each enabled entry point. Confirm that an authorized
  producer can open and close its session and that the browser receives the
  picture. `Ready` confirms the runtime listener is ready. The browser
  check confirms the route and BMC console.
- From an unrelated Pod in the isolated test cluster, attempt one TCP
  connection to the ready session's RFB endpoint on port 5900. Expect it
  to fail. Repeat through the approved proxy and expect a working
  browser console. Kubernetes combines the allow rules of all matching
  NetworkPolicies.
- Confirm the matching session reaches `Closed`, its runtime Pod is gone,
  and the next authorized request can acquire the target. Use the
  [fixture browser harness](firmware.md#kubernetes-fixture-browser-check)
  for deterministic framebuffer, input and reconnect checks on a fixture.

| Status or symptom | What to check |
| --- | --- |
| Helm deploys, then session writes fail at admission | Verify the Service endpoints, certificate DNS SAN, and CA bundle. Confirm that the caller's ServiceAccount matches the entry point. |
| `Pending / BindingDenied` | Compare the source, target, entry point, backend, profile, access mode and duration against the installed site binding. |
| `WaitingForCredentials` or `CredentialsUnverified` | Check the Secret name, immutability, gate label, and live session UID in the owner reference. Inspect metadata only. |
| `Starting / WaitingForRuntime` | Check the runtime Pod's events for image pull, credentials volume, scheduling and readiness failures. |
| `Ready` with a blank or inaccessible viewer | Check the viewer origin, session and ticket deadlines, proxy route, BMC certificate and backend. |
| `Closing / RuntimeCleanupUnknown` or `UpstreamCleanupUnknown` | Check the matching runtime Pod's UID and termination evidence. Keep the target claim until upstream cleanup is confirmed. |

Record the relevant status reasons, checkout and image revisions, and test
results. Redact cookie values, tickets, BMC credentials and runtime stop
tokens before sharing diagnostics.
The operator guide covers [preflight and diagnosis](operator-guide.md#preflight-and-diagnose)
and [claim recovery](operator-guide.md#recover-a-claim-when-cleanup-is-uncertain).

## Upgrade and rollback

Keep the native viewer route independent of Services removed by a general
gateway rollback. Removing a referenced Service can cause an ingress reload
and interrupt unrelated WebSockets. Before and after the change, send a
keystroke through the same native viewer to check that its connection survived.

1. Record the active workload revision, reviewed values, conductor provider
   and proxy route. Close affected sessions through their originating path
   and wait for `Closed` before changing or removing the workloads.
2. Review the schema and stored objects before changing a CRD. The CRD
   chart bootstraps the API. Manage later schema changes explicitly,
   including field ownership and compatibility with the prior workload.
   [Helm CRD lifecycle](https://helm.sh/docs/v3/topics/charts/#limitations-on-crds)
3. Upgrade the workload release with `helm upgrade`. Rerun the smoke test.
   If needed, restore the previous workload with
   `helm rollback consolekit <revision> -n "$namespace" --wait` after
   verifying that it supports the installed schema. This rolls back the
   entire workload release.
4. For an Ironic rollback, restore the prior conductor image and provider
   and verify its native viewer route before uninstalling the workload.
   Preserve the External proxy, site-owned Secrets, CRDs and any claims
   that still need reconciliation. Delete a Managed proxy CR only when you
   intend to remove the Deployment and Service owned by that resource.
