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

## Start here

From the repository root, use Python 3.12, uv, Go 1.23.1 or newer, and Make
to set up the checkout and run the unit tests.

```sh
uv sync --locked --python 3.12 --all-extras
make test-unit
```

- [Development guide](docs/development.md) for the code map, image builds,
  targeted checks, and a test matrix.
- [Local browser quickstart](docs/firmware.md#fixture-smoke-test) for a
  disposable graphical console using Docker Compose and stock noVNC.
- [Kubernetes deployment](docs/deployment.md) for Helm installation,
  Ironic and general BMC configuration, verification, and rollback.
- [OpenBMC firmware qualification](docs/firmware.md#required-openbmc-reference-test)
  and [OpenBMC use cases](docs/openbmc.md).
- [Test your firmware without a physical node](docs/firmware-emulation.md)
  for the emulator setup and a worked OpenBMC example.
- [Test a deployed lab BMC](docs/firmware.md#other-firmware) for direct
  ConsoleKit runtime validation against an existing endpoint.
- [Backend and adapter interfaces](contracts/README.md) and
  [backend profiles](docs/profiles/README.md).
- [Graphical validation guide](docs/verification.md) for browser input, expiry,
  reconnect and cleanup checks.
- [Operator guide](docs/operator-guide.md) for operator tools, claim recovery,
  backend adoption, and cross-site mutual TLS.

ConsoleKit source is licensed under Apache-2.0. Upstream images, firmware,
and stock noVNC assets carry their respective licenses.
