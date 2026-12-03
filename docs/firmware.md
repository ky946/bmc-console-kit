<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# Test graphical consoles and firmware

Start with the Compose fixture to check stock noVNC and the runtime. Use
the OpenBMC reference test to exercise a firmware endpoint, or supply your
own endpoint with a firmware profile. Run host commands from the repository
root after installing the development tools. [Development setup](development.md)

## Fixture smoke test

Use a running Docker engine, the Compose plugin, and a Playwright Chromium
installation. Install Chromium once. On Linux, install its host dependencies
using Playwright's `install-deps chromium` command if the browser reports
missing libraries. If you already have a compatible Chromium executable,
set `CHROMIUM_PATH` to its path and skip the browser download.

```sh
uv run --locked --with playwright python -m playwright install chromium
docker compose up --build -d
docker compose ps
curl --fail --silent --show-error --retry 10 --retry-connrefused \
  --output /dev/null http://127.0.0.1:16080/vnc.html
uv run --locked --with playwright python -m tests.browser
```

Expect `PASS stock noVNC picture, KIT42 exactly once, reconnect`. For a
manual check, open `http://127.0.0.1:16080/vnc.html?autoconnect=1&path=websockify`,
focus the canvas, type `KIT42`, and read `http://127.0.0.1:18080/text`. Reload
the viewer and confirm the text remains `KIT42`. The browser harness requires
an empty fixture before its first connection. Use `docker compose restart fixture`
to clear the test screen between runs. The runtime lasts 15 minutes from
container start. Restart it if it has reached that deadline.

Use `docker compose logs --tail=80 fixture runtime viewer` to diagnose
startup errors and `docker compose down` to stop the fixture. The published
viewer and input observer ports bind to loopback.

## Kubernetes fixture browser check

Use this harness when your [general API deployment](deployment.md#general-consoles)
has the repository's RFB fixture as its target and a reachable observer.
Use an HTTPS ingress, an authorized fixture subject, and its protected
identity signing key file. Set the fixture binding and gateway policy to
allow `ReadWrite` for at least 120 seconds. Use a fresh empty fixture screen.

```sh
uv run --locked --with playwright python -m tests.browser \
  --origin https://console.example.org \
  --observe http://127.0.0.1:18080/text \
  --identity-key /path/to/restricted/identity-key \
  --subject fixture-operator --target fixture
```

Use the actual observer URL, or forward the fixture observer port to loopback.
The harness creates the session, requests a viewer ticket, checks the picture
and input, and prints `PASS Kubernetes session cleanup` after close is
confirmed. Use `--fixture-tls` only with an isolated test ingress whose
certificate is intentionally untrusted. Use normal verified HTTPS for site
validation.

## Required OpenBMC reference test

Use Linux, Go, OpenSSL, curl, uv and a `qemu-system-arm` that supports
`bletchley-bmc`. Check `qemu-system-arm -machine help` for that model or set
`QEMU_SYSTEM_ARM` to a compatible binary. The runner verifies the image's
SHA-256, pads a working copy to the simulated flash size, and boots it in
snapshot mode. [Pinned OpenBMC Bletchley image](https://jenkins.openbmc.org/job/latest-master/label=docker-builder,target=bletchley/1802/)

Create a permission-restricted directory containing the upstream
emulator's `username` and `password` files with one value per file and
no trailing newline. Use the credentials documented for the disposable
firmware image. Keep this directory outside the project.

```sh
make test-firmware FIRMWARE_CREDENTIALS=/path/to/emulator-credentials
```

The test may take several minutes to download and boot the guest. Leave
loopback ports 15900, 18083, and 18445 free. Success ends with
`{"check": "openbmc-bletchley-1802", "outcome": "passed"}` after the individual
`PASS` lines. If the artifact cannot be fetched, the reference runner accepts
a verified copy named `bletchley-1802.mtd` in `artifacts/openbmc/`. The runner
verifies the same SHA-256 on cached and downloaded artifacts.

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

The direct test connects the BMC Console Kit runtime to the firmware's own HTTPS
and KVM endpoints from a Linux development machine. The automated check uses
an RFB test client and requires no Kubernetes, Ironic or browser. Start with
a supplied BMC image or a test BMC already running the exact firmware.
To boot your own image and wire up a virtual screen on one workstation,
follow the [hardware-free firmware guide](firmware-emulation.md).

```text
RFB test client -> BMC Console Kit runtime -> firmware HTTPS/WSS KVM -> host screen
  test runner ------------------------------------ HTTP -------> input observer
```

### 1. Identify the image and test target

Record the server and BMC model, board revision, firmware version, and
whether the artifact is a full BMC boot image, a vendor update package,
or host BIOS/UEFI. Use the vendor's image manifest or instructions to
confirm the format. Record the checksum of the original file.

```sh
firmware=/path/to/firmware-image
file -- "$firmware"
sha256sum -- "$firmware"
```

| Starting point | Where to test |
| --- | --- |
| BMC boot image for a supported board | Boot a disposable working copy in the vendor-supported emulator or a QEMU machine for that board. |
| BMC update package | Follow the vendor's emulator update procedure with a compatible base image, or use a physical BMC set aside for testing that already runs that version. |
| Host BIOS/UEFI | Boot the firmware on a compatible emulated or physical host. Use a KVM-capable BMC or supported emulator to expose that host screen to BMC Console Kit. |

### 2. Boot the firmware and confirm HTTPS

For emulation, check the machine list on the QEMU binary for the
firmware's CPU architecture. The example checks ARM boards.

```sh
"${QEMU_SYSTEM_ARM:-qemu-system-arm}" -machine help
```

Use the board-specific flash layout, storage type, and launch procedure
with a writable copy or snapshot of the image. Retain the original
artifact. Capture the serial boot log and confirm the BMC reaches login
and reports the expected firmware version. Forward guest HTTPS to a
loopback port, such as `127.0.0.1:18445`. The
[Bletchley reference runner](../tests/firmware/reference.py) shows the
MTD geometry, HTTPS forwarding, serial setup, and host relay for its
exact board. Use the pinned runner for the pinned reference image.

For a live test BMC, record the exact model and running version and use
its approved management endpoint. For either route, use the firmware's
documented KVM path, an authorized test login, and the CA that issued
its HTTPS certificate. Use a hostname or IP covered by the certificate.
Confirm verified TLS and a Redfish response before testing KVM.

```sh
origin=https://127.0.0.1:18445
ca_file=/path/to/firmware-ca.crt
curl --cacert "$ca_file" --max-time 5 --silent --show-error \
  --output /dev/null --write-out 'Redfish HTTP %{http_code}\n' \
  "$origin/redfish/v1/"
```

The firmware harness accepts a Redfish response of HTTP 200, 401, or
403 at this stage. This confirms reachability and TLS. Authentication
and KVM access are checked separately.

### 3. Prepare the host screen and input observer

Use a disposable host screen with an empty text field. The automated
runner needs RFB 3.8, a complete 32-bit Raw framebuffer, and an HTTP
observer that returns the exact input text as plain text. Typing the
test value must visibly change the framebuffer so the runner can verify
video after reconnect.

If the emulated firmware supports forwarding its host video and input
to an RFB surrogate, start the repository fixture in a separate terminal
and connect the firmware's host-side forwarding to it using the
board-specific procedure. BMC Console Kit still connects to the *firmware's*
KVM endpoint.

```sh
FIXTURE_BIND_ADDRESS=127.0.0.1 FIXTURE_PORT=15900 FIXTURE_OBSERVE_PORT=18083 \
  uv run --locked --all-extras python -m tests.fixtures.rfb_server
```

Confirm the observer serves an empty response before the first connection.
If you use a different host fixture, substitute its observer URL. Restart
or clear the text field before repeating the test.

```sh
curl --fail --silent --show-error http://127.0.0.1:18083/text | wc -c
```

### 4. Configure and run BMC Console Kit

Copy the [emulator profile](examples/emulator.yaml) into a work directory
outside the checkout. Use the exact KVM URL for `endpoint`. Set `backend`
to the registered transport for that firmware, such as `openbmc` for
Redfish session login or `ami` for the supported Basic-authenticated
KVM interface. Keep `username` and `password` in separate files without
trailing line endings. The profile resolves `credentialsDirectory` and
`caFile` relative to itself.

```sh
work_dir=$(mktemp -d -t consolekit-firmware.XXXXXX)
install -d -m 700 "$work_dir/credentials"
cp docs/examples/emulator.yaml "$work_dir/emulator.local.yaml"
install -m 600 /path/to/test-credentials/username "$work_dir/credentials/username"
install -m 600 /path/to/test-credentials/password "$work_dir/credentials/password"
install -m 600 "$ca_file" "$work_dir/ca.crt"
```

Edit `endpoint`, `backend`, and `inputCheck.observationURL` in the copied
profile. Leave `inputCheck.value` and `inputCheck.expected` at
`KIT42` for an empty input field. A custom test value must be printable
ASCII, with one to 16 characters.

```sh
make test-firmware FIRMWARE_PROFILE="$work_dir/emulator.local.yaml"
```

To include an out-of-tree backend for one run, supply its
[plugin wheel](../contracts/README.md#bmc-backend) to uv.

```sh
uv run --locked --all-extras --with /path/to/example_backend-0.1.0-py3-none-any.whl \
  python -m tests.firmware.run --profile "$work_dir/emulator.local.yaml"
```

### 5. Verify and record the outcome

Success prints `{"check": "firmware-rfb", "outcome": "passed"}` after the
stage results.

| Stage | Expected evidence |
| --- | --- |
| TLS and access | Redfish responds with verified TLS. An anonymous KVM request receives HTTP 401 or 403. |
| Authenticated KVM and video | The backend opens the KVM stream and the runtime receives a complete, nonblank framebuffer. |
| Input and reconnect | The observer receives `KIT42` exactly once. A second attachment shows the changed framebuffer and the same text. |
| Read-only | Video works and the observer text stays unchanged after a write attempt. |
| Close | The RFB stream reaches EOF and the backend confirms transport cleanup, including Redfish logout for OpenBMC. |

If a test stops early, record the last passing stage and the firmware or
runtime error. A KVM 404 points to the endpoint path or firmware KVM
availability. A Raw framebuffer error can indicate a mismatch with the
test fixture's expected frame format. Restart the controlled screen
before retrying a write test.

If the board boots without a usable KVM endpoint, record the boot and
Redfish result. Use a compatible target for the console checks.
If the KVM stream works but the target lacks an input observer or the
required framebuffer format, use a [deployed BMC Console Kit viewer](deployment.md#verify-the-installation)
to check video, keyboard, pointer, reconnect, and read-only access by hand.
Record which checks you ran manually. Test recovery actions on the exact
hardware and firmware you intend to deploy.

Keep the image checksum, board and firmware versions, emulator version if
used, BMC Console Kit revision, backend, and test results. Redact credentials
and session tokens from logs. When finished, stop the fixture and emulator
and remove the disposable credentials and writable image state.
