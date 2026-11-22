# Kubernetes deployment

Use a Kubernetes 1.32 or newer cluster with a NetworkPolicy implementation.
Use a dedicated namespace for the general entry point. Native Ironic
deployments may use the conductor namespace after reviewing existing RBAC
and effective network policies. Kubernetes combines allowed traffic from
all matching policies. Verify effective isolation before enabling consoles.

## Installation

1. Build the operator, runtime and optional general gateway images. Record
   their digests. Prepare a reviewed inventory and versioned profile for
   each target. Aliases for the same BMC use one canonical target.
2. Provision an admission serving certificate for
   `consolekit-admission.<namespace>.svc` and store it in a TLS Secret.
   Set its Secret name and base64-encoded issuing CA in the workload values.
   Rotate the serving cert and CA together within the site's maintenance
   procedure.
3. Install the CRDs and workload charts with the site values. Use one
   workload release per namespace. CRD changes need explicit version
   review and application when upgrading a release. Check field ownership before transferring the schema from Helm bootstrap to the migration manager.
4. Check both deployments and admission before allowing opens. Confirm that
   a regular workload cannot connect to a session's RFB port. Reserve enough
   session lifetime for image pulls and startup.

```sh
helm upgrade --install consolekit-crds ./chart/bmc-console-kit-crds
helm upgrade --install consolekit ./chart/bmc-console-kit \
  --namespace consolekit --create-namespace --values site.local.yaml
kubectl -n consolekit get consolesessions
```

## General consoles

Create separate high-entropy signing keys as `identity-key` and `ticket-key`
in the configured keys Secret. Store `gateway.json` in the configured
settings Secret. That file contains `origin`, `namespace`, `entryPointRef`
and a `targets` mapping. Each target references an approved `binding`,
permitted `subjects`, `accessModes` and a `credentialsDirectory` under
`/var/run/consolekit/inventory`. Store `username`, `password` and
`ca.crt` there via the inventory Secret. The K8s session receives its own
immutable, owner-bound copy.

Configure one HTTPS origin. Route `/v1/` to `consolekit-api` and stock
noVNC assets and `/websockify` to `consolekit-viewer`. Disable URL query
logging and preserve the browser Origin and WebSocket upgrade. The
initial gateway combines stock noVNC with an aiohttp WebSocket relay for
authorization rechecks during active streams. The Compose fixture uses
the upstream websockify executable with a fixed local route.

The site's authenticated login component issues an HMAC-SHA256 credential
over a base64url-encoded JSON payload. Include `sub`, Unix `exp` and
`aud: consolekit-browser-v1`. Set it as a Secure, HttpOnly, SameSite=Strict
`__Host-consolekit` cookie with Path=/, after site authentication. The
machine API also accepts that credential as Bearer authorization. Give
the login component the identity signing key only. It needs a distinct
credential for any unrelated application. Keep the login credential
short-lived, and require authentication again when it expires.

- `POST /v1/sessions` with `Idempotency-Key`, target, access mode and
  optional duration. Keep the original key for retries.
- `GET /v1/sessions/{name}` gives the phase and a redacted reason.
- `POST /v1/sessions/{name}/ticket` returns a stock noVNC viewer URL for
  the caller's active browser login. Tickets expire within 45 seconds.
- `DELETE /v1/sessions/{name}` requests closure. Poll for `Closed` to
  confirm cleanup.

## Ironic consoles

Install `consolekit[kubernetes]` into the native conductor environment.
Use a pinned Ironic release with the console container provider API. Select
`consolekit` as the existing `[vnc]container_provider` and mount a
conductor-owned JSON config at `/etc/consolekit/ironic.json`. Set
`namespace`, `conductor` (matching Ironic's configured host),
`deploymentID`, `entryPointRef`, and a `nodes` map keyed by Ironic node
UUID. Each node value is an approved binding plus `caDirectory`.
The BMC credentials come from Ironic's parsed Redfish driver information.

The existing `redfish-graphical` console interface still handles enable,
URL/token creation and disable. An `IronicConsoleProxy` in `External`
mode observes an existing Service without adopting it. `Managed` mode
takes an upstream image digest, port, service name and a site-owned Secret
with `ironic.conf`. Enable the upstream proxy with `[vnc]enabled = true` and keep existing Keystone, RPC and TLS configuration.
Validate the actual upstream image and noVNC route on a test node before
a conductor-wide switch.

## Close and rollback

A session has an absolute runtime deadline. Closing cuts new attachments
and requests a bounded runtime stop. Normal cleanup requires matching Pod
identity and a successful runtime termination record. A missing or failed
Pod can leave a claim in `Closing`. Check the holder and confirm the
runtime and upstream KVM session have stopped before an administrator
clears a claim. Never clear a claim based on age alone.

Close the sessions for the affected entry point and verify their terminal
phase before uninstalling workloads. Restore the Ironic provider value
from the prior deployment, verify the original console route, and keep
the external proxy and Secrets in place. Review and preserve CRDs and
remaining claims before a schema rollback.
