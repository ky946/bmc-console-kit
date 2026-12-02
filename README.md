# BMC Console Kit

BMC Console Kit is a simple BMC console toolkit. It connects existing Ironic console
workflows and approved BMC inventory to time-limited graphical and host serial
console sessions. Sites can use their existing OpenStack console proxies or
integrate the inventory API with stock noVNC, a portal terminal or the BMC Console Kit
terminal CLI. Kubernetes and Helm manage the session lifecycle.

The Python distribution is `bmc-console-kit`. Use `import bmc_console_kit`
in Python code, or `from bmc_console_kit.client import ConsoleClient` for the SDK.

## Architecture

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
                approved BMC or UART transport

  Ironic noVNC proxy ----+
                         +--> RFB runtime ----> BMC KVM
  noVNC via gateway -----+

  Nova serial proxy -----+
                         +--> serial runtime -> host UART
  CLI or portal gateway -+
```

The operator grants one session ownership of a target and starts its runtime
Pod. Viewers attach through the proxy or gateway for their access path.
A ready RFB listener still needs a browser check for video and input.

The Python package and both Helm charts use version `0.1.0`. The Kubernetes
CRDs use the `v1alpha1` API. Production support for a BMC model requires a close
and input test on the exact firmware.

## Start here

From the repository root, use Python 3.12, uv, Go 1.26.11 or newer, and Make
to set up the checkout and run the unit tests.

```sh
uv sync --locked --python 3.12 --all-extras
make test-unit
```

- [Development guide](docs/development.md) for the code map, image builds,
  targeted checks, and a test matrix.
- [Example Helm values](docs/examples/site-values.yaml), [Ironic values](docs/examples/ironic-values.yaml)
  and [serial inventory settings](docs/examples/serial-gateway.json).
- [Contribution guide](CONTRIBUTING.md) for Gerrit reviews and reporting issues.
- [Local browser quickstart](docs/firmware.md#fixture-smoke-test) for a
  disposable graphical console using Docker Compose and stock noVNC.
- [Kubernetes deployment](docs/deployment.md) for Helm installation,
  Ironic and general BMC configuration, verification, and rollback.
- [OpenBMC firmware qualification](docs/firmware.md#required-openbmc-reference-test)
  and [OpenBMC use cases](docs/openbmc.md).
- [Test your firmware without a physical node](docs/firmware-emulation.md)
  for the emulator setup and a worked OpenBMC example.
- [Test a deployed lab BMC](docs/firmware.md#other-firmware) for direct
  BMC Console Kit runtime validation against an existing endpoint.
- [Backend and adapter interfaces](contracts/README.md) and
  [backend profiles](docs/profiles/README.md).
- [Graphical validation guide](docs/verification.md) for browser input, expiry,
  reconnect and cleanup checks.
- [Operator guide](docs/operator-guide.md) for operator tools, claim recovery,
  backend adoption, and cross-site mutual TLS.
- [Host serial adoption guide](docs/serial.md) for Ironic, inventory, NICo tenant
  SSH and cross-site access. See the [cross-site access guide](docs/cross-site-access.md) and
  [serial validation guide](docs/serial-validation.md) for transport and performance tests.

BMC Console Kit is copyright © 2026 Wistron. The source is licensed under
[Apache-2.0](LICENSE). See [NOTICE](NOTICE) for the project copyright notice.
Upstream images, firmware, and stock noVNC assets carry their respective licenses.
