<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# Validate host serial consoles

Run these checks from the repository root after installing the development
tools. Use a disposable guest or a loopback fixture with a known byte
sequence. [Development setup](development.md)

## Transport checks

| Path | Command | Additional tools |
| --- | --- | --- |
| Host UART | `make test-serial` | Linux, GNU binutils, QEMU x86, socat |
| OpenBMC firmware | `make test-firmware-serial FIRMWARE_CREDENTIALS=/path/to/emulator-credentials` | QEMU ARM and x86, GNU binutils, curl |
| IPMI SOL | `make test-serial-sol` | OpenIPMI `ipmi_sim`, ipmitool, a POSIX pseudo-terminal |
| Rack serial server | `make test-serial-rack` | uv installs pySerial for the independent test server |
| Out-of-tree backend | `make test-backend` | Python 3.12 and the host UART test tools |
| Tenant-scoped NICo SSH | `uv run --locked --all-extras pytest -q tests/test_serial.py tests/test_gateway_mtls.py -k nico` | Local SSH and gateway fixtures |

- **Host UART and backend wheel.** A read-only observer leaves the boot
  countdown running. A writer interrupts it, receives the recovery prompt,
  detaches, and can reconnect. The backend test also installs the example
  wheel in its own environment and discovers its entry point.
- **OpenBMC.** The runner boots a copy of the pinned Romulus firmware. Use
  QEMU ARM and x86 10.0.13 for the reference commands. Supply `username`
  and `password` files containing the emulator login with no trailing
  newline. The runner uses the management UART to provision a temporary SSH
  key and verify the guest host key. A separate host UART carries console
  bytes. Verify output, input, read-only observation, expiry, and cleanup.
- **IPMI SOL and RFC 2217.** The encrypted SOL simulator transfers control
  bytes, refuses a competing attachment, and can reopen after cleanup.
  Verify the cipher suite on a physical target separately. The independent
  RFC 2217 server exchanges all 256 byte values and permits reconnect.
- **NICo SSH.** The tenant fixture checks the instance and SSH identity.
  Reassign the target or withdraw the grant and check that the active
  connection closes and the old ticket is refused.

## Gateway and native access

- Run `uv run --locked --all-extras pytest -q tests/test_gateway_mtls.py`
  for CLI attachment, read-only enforcement, writer handoff, ticket expiry
  and reassignment. Verify the terminal settings are restored after detach.
- On a disposable OpenStack deployment, follow the [native serial setup](serial.md#enable-native-openstack-serial-consoles).
  Open the tenant serial URL and exchange a known byte sequence. Request
  another URL while typing, disable the console, then reopen it. Verify that
  ongoing input survives the second lookup and the old session cannot access
  the replacement.
- For a portal that spans two sites, exercise API and viewer connections,
  certificate rotation and grant withdrawal through the
  [cross-site procedure](cross-site-access.md#verify-a-cross-site-deployment).
  Run `uv run --locked --all-extras python -m tests.site_console --help`
  for the installed-path smoke test. It takes the API and viewer origins,
  the edge certificate and key, a CA, a site-issued identity file, and two
  disposable targets. Use an RFB fixture and a UART fixture that emits
  `UART ready`. Confirm both modes can attach, reconnect with fresh tickets,
  and close using the same portal login.

## Performance

Run the following checks on Linux. Compare revisions on the same machine
with the same interpreter, CPU allocation and workload. Measure the actual
site route separately when setting latency targets.

```sh
make test-serial-load
uv run --locked --all-extras pytest -qs tests/test_gateway_mtls.py -k 'echo_latency or (installed_serial_cli and mixed)'
```

The first command measures input echo, ordered output, slow-observer eviction,
and cleanup with one writer and eight concurrent runtimes. The second measures
the mTLS gateway and installed CLI under simultaneous keyboard input and host
output. Compare the 95th percentile of input latency along with throughput.

### Rack serial receive performance

Run `make test-rfc2217-load` to measure the decoder and loopback TCP receive
path. Check the decoded byte stream and its completion at EOF before
comparing throughput or CPU time. Pair it with `make test-serial-rack` for
independent protocol interoperability.
