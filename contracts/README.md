# ConsoleKit v1 interfaces

The Kubernetes API is `consolekit.io/v1alpha1`. The installed CRD is the
canonical wire schema for producers. A trusted producer resolves an
approved platform resource into a canonical target, creates
`ConsoleSession`, and adds a same-name immutable Secret containing the
BMC credentials. It supplies the actual session UID in the Secret owner
reference. It checks generation and UID when observing readiness, sets
`desiredState: Closed` for close, and waits for observed cleanup.

A BMC backend distribution exposes a class in the
`consolekit.backends.v1` Python entry point group. The class receives an
approved endpoint and mounted credentials. Its asynchronous `open`
method returns a connection with `read`, `send` and `close`.
Declare `UncertainOpen` when a request may have started the remote
session and cleanup cannot be verified. The boolean returned by
`close` records the transport-specific closure evidence.

Build the plugin alongside the ConsoleKit runtime in a separate image
that exposes the `consolekit-runtime` command. The operator supplies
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
