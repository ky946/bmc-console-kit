<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# BMC Console Kit

BMC Console Kit provides time-limited graphical and host serial access to
bare-metal servers. It works with the existing Ironic noVNC and Nova serial
proxies. A site can also expose consoles from its BMC inventory through stock
noVNC, a portal terminal, or the `consolekit-ctl` command. Install it on
Kubernetes with Helm.

## Start here

| Goal | Guide |
| --- | --- |
| Try a console locally without hardware | [Docker Compose browser quickstart](docs/firmware.md#fixture-smoke-test) |
| Install on Kubernetes | [Deployment guide](docs/deployment.md) and [example values](docs/examples/site-values.yaml) |
| Set up a console path | [Ironic graphical consoles](docs/deployment.md#ironic-consoles), [general graphical consoles](docs/deployment.md#general-consoles), or [host serial consoles](docs/serial.md) |
| Operate, diagnose, or recover a session | [Operator guide](docs/operator-guide.md) |
| Test firmware or a deployment | [OpenBMC reference firmware](docs/firmware.md#required-openbmc-reference-test), [your firmware in an emulator](docs/firmware-emulation.md), [graphical checks](docs/verification.md), and [serial checks](docs/serial-validation.md) |
| Extend or contribute to the project | [Development guide](docs/development.md), [contribution guide](CONTRIBUTING.md), and [extension interfaces](contracts/README.md) |

## Architecture

```text
  Ironic conductor + provider      Inventory Console API
                 \                         /
                  +---- ConsoleSession ----+
                             |
                     Kubernetes operator
                             |
                target claim and runtime Pod

  Ironic noVNC proxy ----+
                         +--> graphical runtime --> BMC KVM
  noVNC via gateway -----+

  Nova serial proxy -----+
                         +--> serial runtime -----> host UART
  CLI/portal via gateway-+
```

The operator claims the target for one session, starts its runtime Pod, and
releases the claim after cleanup. The proxy or gateway carries viewer traffic
to that runtime. [Cross-site access](docs/cross-site-access.md) explains how
gateways authenticate each other and reuse the site's login.

The Python package and both Helm charts use version `0.1.0`. The Kubernetes
CRDs use the `v1alpha1` API. Before deploying to a BMC model, verify input
and session cleanup on the firmware you intend to run. [Backend profiles](docs/profiles/README.md)

## Build and test locally

From the repository root, use Python 3.12, uv, Go 1.26.11 or newer, and Make
to set up the checkout and run the unit tests.

```sh
uv sync --locked --python 3.12 --all-extras
make test-unit
```

The `bmc-console-kit` distribution provides the `bmc_console_kit` Python
package. Import `ConsoleClient` from `bmc_console_kit.client` to call the
inventory API. [Python client example](docs/operator-guide.md#cli-and-python-client)

## License

BMC Console Kit is licensed under [Apache-2.0](LICENSE). See [NOTICE](NOTICE)
for copyright and attribution.
Upstream images, firmware, and stock noVNC assets carry their respective licenses.
