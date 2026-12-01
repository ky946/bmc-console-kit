# Console operations and recovery

Use the CLI or Python client to manage console sessions, diagnose connection
problems and recover target claims. This guide also covers backend plugins
and mutual TLS between gateways.

## Input and recovery guarantees

The runtime watches for viewer EOF independently of the input buffer and
discards queued keystrokes on disconnect. If pending viewer input exceeds
128 KiB, it closes the connection and discards the backlog. It retains
held-key and pointer state until release writes complete and attempts any
remaining releases before closing the upstream transport. A failed reset
or ambiguous upstream close leaves the runtime unavailable for a new
attach. Continue to qualify input effects on the actual BMC firmware.

The operator can release a matching Pod's claim after the runtime reports
an allowlisted configuration failure from before it opened its listener.
This covers missing backend registration, malformed runtime settings, and
invalid TLS configuration. Backend constructors and import-time code must
finish without starting an upstream session. The backend opens connections
in its asynchronous `open()` method. After an ambiguous start or stop, the
operator retains the claim for investigation.

## CLI and Python client

The installed wheel provides `consolekit-ctl`. The Python client is
`bmc_console_kit.client.ConsoleClient`. Both use the inventory API and the site's
short-lived identity credential. For browser viewing, the site login still
sets the same-origin cookie for the same actor.

```sh
origin=https://console.example.org
identity_file=/path/to/restricted/identity
consolekit-ctl open node-001 --idempotency-key example-open-request \
  --origin "$origin" --identity-file "$identity_file" --access ReadOnly
```

Use the returned session name with `status NAME`, `wait NAME Ready`,
`ticket NAME`, `close NAME`, and `wait NAME Closed`. Each command takes
`--origin` and `--identity-file`. Reuse the original idempotency key for
a retry of the same open. Treat `ticket` output as a short-lived
credential. Use `--ca` for a private HTTPS issuer. For a direct trusted
peer link, supply `--client-cert` and `--client-key` together.

```python
from pathlib import Path

from bmc_console_kit.client import ConsoleClient

identity = Path("/path/to/restricted/identity").read_text().strip()
with ConsoleClient("https://console.example.org", identity) as console:
    session = console.open("node-001", "example-open-request", access="ReadOnly")
    name = session["name"]
    try:
        console.wait(name, "Ready")
        viewer = console.ticket(name)
        # Deliver viewer["viewerURL"] to the signed-in browser while the session is open.
    finally:
        console.request_close(name)
        console.wait(name, "Closed")
```

Keep the session open while the browser uses the returned link. The example
demonstrates the API lifecycle, including waiting for cleanup. Use the
[deployment guide](deployment.md#exercise-the-ironic-api) for native Ironic
enable, show, and disable.

### Preflight and diagnose

Validate the rendered site policy using the operator binary. Extract
`data.site.json` from the `consolekit-site` ConfigMap in the Helm output
and save it to `site.local.json`. Run this command using the operator
image or the local Go checkout. The check uses the same rules as operator
startup, including target bindings, profile references, proxy peers and
backend image digests.

```sh
cd operator
go run . --check-site /path/to/site.local.json
```

Prepare a copy of the [runtime configuration](../contracts/runtime-config.schema.json)
for the selected endpoint, with a future `expiresAt` and the reviewed pacing
value. Use a credentials directory with `username`, `password` and the BMC
trust bundle in `ca.crt` where required by the backend. Keep the stop token and
credentials private. Run the configuration check in the same runtime image
or installed-wheel environment as the plugin.

```sh
consolekit-ctl preflight --config /path/to/runtime.local.json \
  --credentials /path/to/restricted/credentials
```

Add `--probe` for a bounded read-only BMC attach from the intended network.
Use an approved fixture or lab target with the existing console drained.
The probe opens a BMC session, reads a Raw RFB rectangle, and verifies
cleanup. It sends protocol and display requests without keyboard or pointer
input. It exits successfully only when it receives a frame and the runtime
confirms cleanup.

| Result | What to check |
| --- | --- |
| `BackendUnavailable` | Package and entry point name in the runtime. |
| `RuntimeConfigurationInvalid` | Endpoint, credentials and profile settings. |
| `TLSValidationFailed` | Trusted CA and server identity. |
| `BMCAuthenticationFailed` | Account, password and firmware console permissions. |
| `BMCUnreachable` / `BackendOpenFailed` | Route from the runtime network and backend logs. |
| `BMCResponseTimeout` | Check the BMC service response and confirm upstream session state before retrying. |
| `KVMHandshakeFailed` / `ConsoleHandshakeTimeout` | Firmware KVM path and supported RFB handshake. |
| `FramebufferUnavailable` / `FramebufferUnsupported` | Capture wiring or framebuffer format. |
| `cleanupConfirmed: false` | Runtime logs and actual upstream session status before retrying. |

Runtime logs use reason codes without attaching upstream URLs, payloads, or
credentials. The Kubernetes `Ready` phase still means the RFB listener is
ready. Use an actual browser or `--probe` to verify the framebuffer.

### Recover a claim when cleanup is uncertain

Use the Kubernetes extra for `diagnose` and `recover`. Run the following
against the intended kubeconfig, context, and namespace. The diagnostic
output includes the current session, Pod and claim identities.

```sh
consolekit-ctl diagnose "$name" --kubeconfig "$kubeconfig" \
  --context "$context" --namespace "$namespace"
```

The operator retries a Pod create after a definite rejection, such as
a quota denial, while the session is still eligible to start. Correct the
cause of the rejection and watch the same session. If creation succeeded
but its UID was never recorded, the operator can recover the UID from the
owned Pod with the expected name and check its termination evidence.
[Operator recovery checks](verification.md#access-revocation-and-operator-recovery)

If the session remains in `RuntimeCleanupUnknown` or `UpstreamCleanupUnknown`, follow these steps.

1. Record the exact session UID, claim UID, and recorded Pod UID.
2. Verify that the old runtime has stopped. If its Pod disappeared on an
   unreachable worker, use the site's node isolation or recovery procedure
   to prove the process can no longer act.
3. Confirm on the BMC that the old upstream KVM session is gone. Record
   evidence under a non-sensitive incident reference.
4. Run the recovery command below to check the current identities. Repeat
   it with `--apply` after confirming both stop conditions. The API
   credential needs access to read the session, Pod and ConfigMap, and
   permission to patch that claim for the apply step.

```sh
consolekit-ctl recover "$name" --uid "$session_uid" --evidence example-recovery \
  --kubeconfig "$kubeconfig" --context "$context" --namespace "$namespace"
```

The tool checks the claim and attempt and refuses a present running or
different Pod. Apply records the evidence and updates the claim only if
its UID and resource version still match the observed object. The
reconciler then performs the ordinary cleanup and releases the claim. Keep
the command result with the incident and wait for `Closed` before reopening
the target. The evidence entry on the claim is removed with the claim.

## Adopt a backend

`make test-backend` builds BMC Console Kit and the
[example backend](examples/backend/) as separate wheels, installs them
into a fresh environment, then runs video, input, pacing and reconnect tests
against local fixtures.

To adopt a packaged backend in Kubernetes, build a runtime image with the
wheel installed and verify that the entry point imports. The
[example Dockerfile](examples/backend/Dockerfile) inherits the base
runtime entry point and non-root user.

```sh
backend_build_dir=$(mktemp -d)
uv build --wheel --out-dir "$backend_build_dir" docs/examples/backend
cp docs/examples/backend/Dockerfile "$backend_build_dir/"
docker build --build-arg CONSOLEKIT_RUNTIME_IMAGE="$runtime_digest" \
  -t "$backend_image" "$backend_build_dir"
docker push "$backend_image"
docker image inspect --format '{{index .RepoDigests 0}}' "$backend_image"
```

Set `runtime_digest` to the reviewed base runtime digest and
`backend_image` to a tag in your registry. Use the pushed digest in
`site.backends.example-loopback.image` with `contract: v1`. Select the same
backend name and profile revision in the target binding and producer
configuration. The example transport serves a plain RFB fixture in an
isolated test environment. For actual BMC firmware use the firmware's
TLS backend and the [hardware-free firmware guide](firmware-emulation.md).
Record the checkout revision, runtime and plugin digests, profile, and the
passing and unavailable qualification stages.

## Cross-site gateway security

An optional mTLS listener protects the inventory API and viewer between a
site edge proxy and BMC Console Kit. The site edge still provides the browser's
public HTTPS origin and login. The TLS client certificate proves the edge
peer identity. The user's existing identity, ticket, and target rules
authorize the console session.

```text
browser --> site edge HTTPS proxy == mTLS ==> BMC Console Kit API / viewer
                                                    |
                                                    +--> local session runtime --> BMC
```

1. Route two private TLS endpoints to `consolekit-api:8080` and
   `consolekit-viewer:8080` with TLS passthrough. The BMC Console Kit server
   certificate must cover the private endpoint DNS names. Keep the runtime
   RFB route within its approved workload network.
2. Issue a client certificate for the edge with a client-auth usage and
   an exact DNS SAN. Mount the BMC Console Kit server chain as `tls.crt`, its
   key as `tls.key`, and the trusted edge issuing CA bundle as `ca.crt`
   in one Secret in the release namespace. Keep the edge client key on
   the edge. Create the workload Secret before deploying the chart.
```sh
kubectl -n "$namespace" create secret generic consolekit-gateway-tls-v1 \
  --from-file=tls.crt="$tls_directory/tls.crt" \
  --from-file=tls.key="$tls_directory/tls.key" \
  --from-file=ca.crt="$tls_directory/ca.crt"
```

3. Set the following values. The allowlist checks DNS SANs on the
   verified peer certificate.

```yaml
general:
  mtls:
    enabled: true
    secretName: consolekit-gateway-tls-v1
    peerNames:
      - edge.console.example.org
```

4. Configure the edge to present its client certificate and verify the
   private server names and CA. Forward the original browser Origin,
   cookies and WebSocket upgrade. Keep `gateway.json` set to the public
   HTTPS origin. The example suppresses edge request logs that could
   include ticket query strings. Use redacted logs for troubleshooting.
   [NGINX configuration example](examples/cross-site-nginx.conf) ·
   [NGINX upstream TLS](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_ssl_verify) ·
   [WebSocket proxying](https://nginx.org/en/docs/http/websocket.html)

Verify the deployment by opening and closing one session through the edge.
At the workload endpoint, exercise a trusted peer, a peer with an unapproved
DNS SAN, a client without a certificate, and valid peer TLS without a valid
user identity. The peer and user layers are both required for session access.

### Rotate the credentials

1. Prepare versioned Secrets and edge files with overlapping CA trust.
   Add a new peer DNS SAN to the allowlist first if the identity changes.
2. Drain affected sessions, roll the workloads to the new Secret, and
   reload the edge. Use a new Secret name so Helm updates the Pod spec.
3. Verify API and WSS connections with the replacement client and server
   certificates. Remove trust for the retired certificates and roll the
   affected components again. Confirm the retired peer can no longer connect.

Workloads read TLS configuration at startup. Apply the previous Secret and
edge configuration to roll back. Sites can carry this authenticated link
over an existing VPN for routing between private networks. The VPN is
operated by the site. Native Ironic uses its existing proxy route.

## Tests

- `make test-unit` includes real loopback certificate rotation, authorized
  WSS, disconnect at 250 and 750 ms, backend preflight, CLI and recovery tests.
- `make test-crds` checks the API schemas against an isolated Kubernetes
  API server. `make test-load` exercises concurrency and viewer limits.
- `make test-backend` exercises the separately installed backend. Use the
  firmware runner to qualify a specific BMC artifact.

Exercise the site's native viewer route and verify exact input on the intended
firmware. [Graphical validation guide](verification.md)
