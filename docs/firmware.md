# Console qualification

## Fixture smoke test

Run in a disposable local Docker environment.

```sh
docker compose up --build -d
uv run --locked --with playwright python -m playwright install chromium
uv run --locked --with playwright python -m tests.browser
docker compose down
```

The stock viewer runs at http://127.0.0.1:16080/vnc.html. The browser check
verifies a complete Raw framebuffer and types `KIT42` into the controlled
test screen. It reconnects and checks that the input appeared exactly once.
Restart the Compose project for a clean screen. The fixture preserves no
real console data. Compose publishes its ports only on loopback.

## Required OpenBMC reference test

Use QEMU 8.2 for the pinned upstream [Romulus build 1802](https://jenkins.openbmc.org/job/latest-master/label=docker-builder,target=romulus/1802/).
The script verifies the SHA-256 before boot and uses a disposable flash
overlay. This test leaves the firmware's bmcweb TLS, Redfish session, KVM
WebSocket and authorization code in the path. The guest's KVM provider
connects to a controlled host surrogate for predictable video and input.

1. Start `tests/firmware/romulus.sh`. Allow up to three minutes for boot.
   Reconnect over `artifacts/romulus/serial.sock` using a serial tool such
   as socat. Use the emulator account for that firmware and keep
   credentials in a local file readable only by the test runner.
2. Compile the temporary fixture relay with
   `CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=6 go build -o artifacts/romulus/fixture-relay tests/firmware/relay/main.go`.
   Start the fixture with `FIXTURE_BIND_ADDRESS=127.0.0.1 FIXTURE_PORT=15900 FIXTURE_OBSERVE_PORT=18083 python3 tests/fixtures/rfb_server.py`.
   Deliver the relay binary to the guest over the QEMU user network.
   Run the relay in the guest so bmcweb's own loopback TCP connection
   reaches the fixture through the QEMU host gateway (10.0.2.2).
3. Issue an emulator server certificate with IP SAN 127.0.0.1. Install
   the key and certificate PEM into the guest at
   `/etc/ssl/certs/https/server.pem` and restart bmcweb. Keep the
   signing key outside the guest and the project. Supply the issuing
   CA to the test runner.
4. Copy the example profile to
   `artifacts/romulus/emulator.local.yaml`, set the endpoint and
   observation URL, and set `credentialsDirectory` to a directory
   containing files named `username` and `password`. Run
   `make test-firmware`. A missing or unverified KVM stage fails the
   check. Restart the fixture between runs to clear its input.
5. Stop QEMU and the fixture and remove the disposable test credentials
   and certificates after verification. Firmware bytes belong in the
   build cache or local artifacts directory.

## Other firmware

Boot an authorized emulation artifact using its vendor's documented board
model and placement. Provide a tested network route, a trusted KVM
certificate, a supported backend plugin, and controlled framebuffer and
input observation. A separately compiled backend registers the same entry
point and can be tested with the same runner.

```sh
make test-firmware FIRMWARE_PROFILE=/path/to/emulator.local.yaml
```

The current test runner expects standard RFB 3.8 with 32-bit Raw updates
from the test host. It verifies TLS, anonymous KVM denial, the authenticated
framebuffer, input delivery after reconnect, read-only enforcement and
close. Supply a reproducible input observer for another firmware or record
the supported stages individually. Keep physical keyboard, pointer, video
and recovery qualification separate from emulator results.
