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

Use Linux, Go, OpenSSL, curl, uv and a `qemu-system-arm` that supports
`bletchley-bmc`. QEMU 10.0.13 is one option. The pinned
[OpenBMC Bletchley build 1802](https://jenkins.openbmc.org/job/latest-master/label=docker-builder,target=bletchley/1802/)
contains the real bmcweb KVM path. The runner fetches the pinned artifact,
verifies its SHA-256, pads a disposable working copy to the simulated
flash size and boots it in snapshot mode.

Create a permission-restricted directory containing the upstream
emulator's `username` and `password` files with one value per file and
no trailing newline. Use the credentials documented for the disposable
firmware image. Keep this directory outside the project.

```sh
make test-firmware FIRMWARE_CREDENTIALS=/path/to/emulator-credentials
```

The runner creates a short-lived test CA and an ARM loopback relay, then
configures the disposable guest over its serial socket. The real bmcweb
TLS service, Redfish login, KVM authorization and WebSocket transport
stay in the test path. A controlled host surrogate produces reproducible
frames and receives keyboard events. All listener ports bind to loopback.
The check leaves the verified upstream firmware in the ignored artifact
cache and removes the guest state and certificates after the test.

The runner requires trusted TLS, anonymous KVM denial, authenticated video,
exact input after reconnect, read-only enforcement and confirmed transport
cleanup. The upstream Romulus build 1802 disables KVM in its bmcweb recipe.
It can exercise Redfish login, and its authenticated KVM upgrade returns 404.

## Other firmware

Boot an authorized emulation artifact using its vendor's documented board
model and placement. Provide a network route, a trusted KVM certificate,
a supported backend plugin, and a controlled framebuffer and input observer.
A separately packaged backend registers the same entry point and can use
the same runner. Copy [the emulator profile example](examples/emulator.yaml)
and point it at the running emulator.

```sh
make test-firmware FIRMWARE_PROFILE=/path/to/emulator.local.yaml
```

The runner expects standard RFB 3.8 with 32-bit Raw updates from the test
host and an HTTP observer that serves the current test text. Record an
individual stage when a firmware only supports a subset. The release
requires the pinned reference test to pass. Physical keyboard, pointer,
video and recovery qualification use the exact hardware and firmware in
the deployment profile.
