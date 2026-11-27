# Validate host serial consoles

Use a disposable guest or a loopback fixture with a known byte sequence.
Follow the [transport setup](serial.md#repeat-the-hardware-free-transport-tests)
for QEMU, the OpenBMC emulator login and the SOL simulator prerequisites.

## Transport checks

| Path | Run from the repository root | What to verify |
| --- | --- | --- |
| Host UART | `make test-serial` | A read-only observer leaves the boot countdown running. A writer interrupts it, receives the recovery prompt, disconnects and reattaches. |
| OpenBMC firmware | `make test-firmware-serial FIRMWARE_CREDENTIALS=/path/to/emulator-credentials` | The pinned Romulus guest authenticates the console account and carries bytes over the host UART. Verify expiry and cleanup. Keep the management console on its separate UART. |
| IPMI SOL | `make test-serial-sol` | The encrypted simulator session transfers control bytes, refuses a competing attachment and can reopen after cleanup. Match the cipher suite separately on the target. |
| Rack serial server | `make test-serial-rack` | The independent RFC 2217 server exchanges all byte values and permits reconnect. |
| Out-of-tree backend | `make test-backend` | Install the example wheel in its own environment and exercise the registered transport with the guest. |
| Tenant-scoped NICo SSH | `uv run --locked --all-extras pytest -q tests/test_serial.py tests/test_gateway_mtls.py -k nico` | The emulated tenant endpoint checks the instance and SSH identity. Change the allocation or withdraw the grant and verify that the active connection closes and the old ticket is refused. |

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

## Performance

Run the following checks on Linux. Compare revisions on the same machine
with the same interpreter, CPU allocation and workload. Measure the actual
site route separately when setting latency targets.

```sh
make test-serial-load
uv run --locked --all-extras pytest -qs tests/test_gateway_mtls.py -k 'echo_latency or (installed_serial_cli and mixed)'
```

The first check measures input echo, ordered output, slow-observer eviction
and cleanup. The second exercises the gateway over mTLS and the installed
CLI under simultaneous keyboard input and host output. Compare input p95
alongside throughput so a bulk-transfer improvement cannot hide slower typing.

### Rack serial receive performance

Run `make test-rfc2217-load` to measure the decoder and loopback TCP receive
path. Check the decoded byte stream and its completion at EOF before
comparing throughput or CPU time. Pair it with `make test-serial-rack` for
independent protocol interoperability.
