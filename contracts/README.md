# BMC Console Kit v1 interfaces

## Platform adapter

The Kubernetes API is `consolekit.io/v1alpha1`. The installed CRD is the
canonical [session schema](../chart/bmc-console-kit-crds/crds/consolesessions.yaml)
for producers. Run the adapter as the ServiceAccount registered under the
entry point in `site.entryPoints` and give it the namespace-scoped producer
Role. The chart binds its built-in Ironic and inventory producers. A
separately deployed producer needs its own RoleBinding.

A trusted producer resolves an
approved platform resource into a canonical target, creates
`ConsoleSession`, and adds a same-name immutable Secret containing the
BMC credentials. The Secret carries `consolekit.io/session-secret: "true"`
and one owner reference to the live session with its API version, kind,
name and UID. Observe the session's `status.observedGeneration` and
`status.sessionUID` when checking readiness. The adapter sets
`desiredState: Closed` for close, and waits for observed cleanup.

The [session client](../bmc_console_kit/core/kube.py) implements the create,
observe, and close operations. The [Ironic adapter](../bmc_console_kit/integrations/ironic.py)
and [inventory gateway](../bmc_console_kit/gateway/app.py) show how the two entry
points map platform identities to these operations.

## BMC backend

A BMC backend distribution exposes a class in the
`consolekit.backends.v1` Python entry point group. The class receives an
approved `Endpoint` and mounted credentials. Its asynchronous `open`
method returns a connection with `read`, `send` and `close`.
Keep imports and constructors free of upstream session or transport
side effects. The runtime can report confirmed startup failure before
the first `open()`.
Declare `UncertainOpen` when a request may have started the remote
session and cleanup cannot be verified. The boolean returned by
`close` records the transport-specific closure evidence.

Build the plugin alongside the BMC Console Kit runtime in a separate image
that exposes the `consolekit-runtime` command. The operator supplies
the [runtime settings](runtime-config.schema.json) at
`/etc/consolekit/runtime.json` and the credential files at
`/var/run/consolekit/credentials`. The runtime serves RFB on 5900 and
accepts an authenticated stop on port 8090. Exit 0 with
`cleanup-confirmed` as the termination message only when cleanup is
confirmed. Add the plugin name, contract `v1` and reviewed image digest
to the backend registry in site values. A site can ship the runtime
and a new plugin together without changing the operator or CRDs.

```toml
[project.entry-points."consolekit.backends.v1"]
example = "example_transport.backend:Backend"
```

Use the [backend unit tests](../tests/test_backends.py) as examples for
testing connection setup, transport errors and shutdown evidence. Use a
[firmware profile](../docs/firmware.md#other-firmware) to run the RFB checks
against the actual emulated endpoint.

### Adopt a separately packaged backend

1. Build the backend wheel with one unique entry point in
   `consolekit.backends.v1`. Build and test it against the same BMC Console Kit
   version used by the runtime image. Keep the transport asynchronous so
   runtime close and deadline tasks can run while the backend is waiting on I/O.
2. Add the wheel and its pinned dependencies to a derived runtime image.
   Preserve the `consolekit-runtime` entrypoint and non-root runtime user.
   Run dependency and entry-point checks during the image build, before
   assigning the image to a target. A failed runtime start can leave a
   target claim awaiting cleanup confirmation.
3. Publish the image and register its digest under `site.backends.<name>`
   with `contract: v1`. Set the matching binding's `backend` and revision
   `profileRef` in the Helm values and producer configuration. The registry
   key must match the entry-point name in the wheel.
4. On one approved fixture or lab BMC, verify the session opens, video and
   input work, disconnect and reconnect succeed, and close returns cleanup
   evidence. Then verify the deployment's real proxy route and access modes.

For a wheel whose dependencies are already in the runtime, this example
extends the image using uv 0.10.9. If the backend needs additional libraries,
install their pinned packages in the build stage before the dependency check.

```dockerfile
ARG CONSOLEKIT_RUNTIME_IMAGE
FROM ghcr.io/astral-sh/uv:0.10.9 AS uv-tool
FROM ${CONSOLEKIT_RUNTIME_IMAGE} AS plugin-build
USER 0
COPY --from=uv-tool /uv /usr/local/bin/uv
COPY example_transport-0.1.0-py3-none-any.whl /tmp/
RUN uv pip install --python /opt/venv/bin/python --no-deps /tmp/example_transport-0.1.0-py3-none-any.whl \
    && uv pip check --python /opt/venv/bin/python \
    && /opt/venv/bin/python -c "from bmc_console_kit.core.backend import backend_factory; backend_factory('example')"

FROM ${CONSOLEKIT_RUNTIME_IMAGE}
COPY --from=plugin-build /opt/venv /opt/venv
```

Pass the approved base image by digest as `CONSOLEKIT_RUNTIME_IMAGE`.
Runtime policy permits traffic to the binding's single approved BMC IPv4
address and port. Design the backend around that endpoint. Backends that need
DNS, a second service port, or an external login service need a reviewed
deployment change. See the [profile settings](../docs/profiles/README.md)
for keyboard pacing and the [deployment guide](../docs/deployment.md) for
the target binding.

## Host serial plugins and producers

In the runtime JSON, a graphical session uses `rfb-3.8-none`. A serial session
uses `serial-raw` for the native Ironic proxy or `serial-gateway-v1` for the
site gateway. Omitting `transport` selects RFB for a graphical session and
the gateway protocol for a serial session. Only the serial gateway accepts
a positive `historySeconds` value, up to 3600. The runtime and the published
schema reject incompatible combinations before a backend opens.

Register a serial backend in the separate `consolekit.serial.v1` entry-point
group. The operator's backend entry uses `contract: serial-v1`. Implement
asynchronous `open`, `read`, `send` and `close` as described in the
[serial guide](../docs/serial.md). Preserve arbitrary bytes including NUL and
carriage return. Return an empty byte string at EOF and confirm close only
after releasing the upstream attachment. The runtime owns writer arbitration,
expiry and bounded observer queues. The example backend distribution exercises
both plugin interfaces.

A producer sets the immutable session field `spec.consoleType` to `Serial`.
Existing manifests default to `Graphical`. A trusted entry point determines the
private protocol from the binding. Inventory uses the gateway serial protocol.
The Ironic serial interface gives the native proxy a raw TCP endpoint.
