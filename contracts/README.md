<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# BMC Console Kit v1 interfaces

Use the platform adapter interface to create and close sessions. Use a
backend plugin to connect the runtime to a BMC or host serial endpoint.

## Platform adapter

The Kubernetes API is `consolekit.io/v1alpha1`. The installed CRD is the
canonical [session schema](../chart/bmc-console-kit-crds/crds/consolesessions.yaml)
for producers. Run the adapter as the ServiceAccount registered under the
entry point in `site.entryPoints` and give it the namespace-scoped producer
Role. The chart binds its built-in Ironic and inventory producers. A
separately deployed producer needs its own RoleBinding.

A trusted producer maps the platform resource to a target, creates a
`ConsoleSession`, and adds an immutable Secret with the same name. Put the
BMC credentials in the Secret. Add the label
`consolekit.io/session-secret: "true"` and one owner reference with the live
session's API version, kind, name, and UID. Check `status.observedGeneration`
and `status.sessionUID` before treating the session as ready. To close it,
set `desiredState: Closed` and wait for confirmed cleanup.

The [session client](../bmc_console_kit/core/kube.py) implements the create,
observe, and close operations. The [Ironic adapter](../bmc_console_kit/integrations/ironic.py)
and [inventory gateway](../bmc_console_kit/gateway/app.py) show how the two entry
points map platform identities to these operations.

## BMC backend

A BMC backend distribution exposes a class in the
`consolekit.backends.v1` Python entry point group. The class receives an
approved `Endpoint` and mounted credentials. Its asynchronous `open`
method returns a connection with `read`, `send`, and `close`.
Keep imports and constructors free of upstream session or transport
side effects. The runtime can report confirmed startup failure before
the first `open()`.
Raise `UncertainOpen` when a request may have opened the remote session and
you cannot verify cleanup. Return `True` from `close()` only after
confirming that the upstream attachment has closed.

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
4. Use a fixture or a physical BMC set aside for testing. Verify that the
   session opens, video and input work, a viewer can reconnect, and the
   runtime confirms cleanup after close. Repeat through the proxy you plan
   to deploy and check each access mode you intend to offer.

The example Dockerfile installs a wheel whose dependencies are already in
the runtime and checks that the entry points load. If a backend needs more
libraries, install their pinned versions before the dependency check.
[Example Dockerfile](../docs/examples/backend/Dockerfile) and
[build commands](../docs/operator-guide.md#adopt-a-backend)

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
