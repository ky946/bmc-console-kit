# ConsoleKit

ConsoleKit is a simple BMC console toolkit. It connects existing Ironic console
workflows and approved BMC inventory to a bounded graphical console session.
Sites can use their existing Ironic proxy and viewer, or use the general API
with stock noVNC. Kubernetes and Helm manage the session lifecycle.

```text
  Ironic conductor + provider           Inventory Console API
          |                                     |
          +----------- ConsoleSession ----------+
                              |
                          Go operator
                    canonical target claim
                              |
                 restricted, per-session Pod
                              |
                approved backend and TLS to BMC

  Ironic noVNC proxy -------------------+       data plane
  Stock noVNC -> ConsoleKit gateway ----+----> Pod RFB -> BMC KVM
```

The operator and CRDs are pre-release. An RFB listener can be ready before a browser has
negotiated console access. Production support for a BMC model requires a close
and input test on the exact firmware.

- [Deploy on Kubernetes](docs/deployment.md)
- [Local fixture and firmware testing](docs/firmware.md)
- [Pre-release validation](docs/verification.md)
- [Backend and adapter interfaces](contracts/README.md)
- [Example site policy](docs/examples/site-values.yaml)

## Development

Install Go 1.23 or newer and uv with Python 3.12. Run `make test-unit` with
both languages available. Container builds use the root Dockerfile targets
`runtime` and `gateway`, plus the Dockerfile in `operator/`. Publish reviewed
images to a registry your cluster trusts and pin the workload and backend
images by digest.

ConsoleKit source is licensed under Apache-2.0. Upstream images, firmware,
and stock noVNC assets carry their respective licenses.
