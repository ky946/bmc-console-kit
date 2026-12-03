<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# Validate your firmware without a physical node

On a Linux workstation, boot your BMC firmware in a compatible emulator and
connect its host-facing console to a test screen. The firmware serves its
own TLS, Redfish, and KVM endpoints. The BMC Console Kit test connects to
those endpoints and checks both the returned video and the input received
by the screen fixture.

```text
Linux workstation                          Emulated BMC
-----------------                          ------------
BMC Console Kit runtime ---- HTTPS / WSS -----> firmware Redfish and KVM
                                                        |
RFB screen fixture <----- raw RFB ------- guest host-console relay
   |
   +---- HTTP /text ----> test runner checks the received keystrokes
```

The test uses CPU emulation and local ports. It needs a compatible
emulator, your bootable image, a test login, and the firmware's KVM path.
Install the tools in the [developer setup](development.md) first. To
check the workstation with a known image, run the
[pinned OpenBMC reference](firmware.md#required-openbmc-reference-test).

## Choose a path for your image

| What you have | How to proceed |
| --- | --- |
| A full BMC boot image for a supported board | Use the matching machine and flash configuration. Confirm the guest boots and reports your firmware version. Then wire up the KVM input and video path. |
| A vendor update package | Use the owner's emulator update procedure with its compatible base image, or obtain a full boot image from the firmware build. |
| Only host BIOS or UEFI | Use a compatible host emulator. Testing its screen through BMC Console Kit also requires an emulated BMC or a supported console bridge between the two guests. |
| Firmware that boots, with no emulated KVM path | Record the boot and reachable Redfish stages. Ask the firmware owner for a KVM-enabled build or a supported way to inject video and receive input. |

Confirm the exact board, CPU architecture, flash geometry, bootloader
requirements, and KVM build options using the image's manifest. The CPU
family alone does not identify a compatible board. [QEMU Aspeed machine list](https://www.qemu.org/docs/master/system/arm/aspeed.html)

For a board other than the example below, use its documented launch and
host-console wiring. Keep the same test interface: a trusted HTTPS origin
and authenticated KVM path, a screen that emits complete 32-bit Raw RFB
3.8 frames, and an HTTP observer that returns exactly the received input.
Use the [direct firmware profile](firmware.md#4-configure-and-run-bmc-console-kit)
once those endpoints work. The current harness checks Redfish at the HTTPS
origin and expects anonymous KVM to receive HTTP 401 or 403.

## Worked example for a compatible Bletchley image

This example uses the same BMC board, ports, and host surrogate as the
[reference runner](../tests/firmware/reference.py). Use it for a
Bletchley-compatible raw flash image with KVM-enabled `bmcweb`, a DHCP
interface supported by QEMU user networking, and an administrative test
login on its serial console. The example uses `socat`, OpenSSL, curl, and
Go on the workstation, and `nc` and `systemctl` inside the guest.

### 1. Prepare the image and run the guest

Run the host commands from the repository root using Bash. Use a QEMU binary
that lists `bletchley-bmc` under `-machine help`. Set `QEMU_SYSTEM_ARM`
to its path if needed. The guest expects 128 MiB of flash in this
configuration. These commands copy a raw image and fill any erased tail
with `0xff`. Use this padding only if the image manifest confirms that
the artifact begins at flash offset zero and omits only the erased tail.

```bash
image=/absolute/path/to/bletchley-flash.mtd
work_dir=$(mktemp -d -t consolekit-emulator.XXXXXX)
printf 'Work directory %s\n' "$work_dir"
sha256sum -- "$image"

(
  set -eo pipefail
  flash_size=$((128 * 1024 * 1024))
  image_size=$(stat -c %s -- "$image")
  if (( image_size < 1 || image_size > flash_size )); then
    printf 'Expected a non-empty Bletchley raw image of at most 128 MiB\n' >&2
    exit 1
  fi
  install -m 600 "$image" "$work_dir/flash.mtd"
  if (( image_size < flash_size )); then
    dd if=/dev/zero bs=1M iflag=count_bytes count="$((flash_size - image_size))" status=none |
      LC_ALL=C tr '\000' '\377' >> "$work_dir/flash.mtd"
  fi
)

"${QEMU_SYSTEM_ARM:-qemu-system-arm}" -machine help
```

When you open another workstation terminal, set `work_dir` to the path
printed above. Start QEMU in the first terminal. It forwards HTTPS on the
workstation's loopback address and writes the guest serial log to the work
directory. [QEMU user networking](https://www.qemu.org/docs/master/system/devices/net.html)

```sh
(
  cd "$work_dir" || exit
  "${QEMU_SYSTEM_ARM:-qemu-system-arm}" -M bletchley-bmc \
    -drive file=flash.mtd,if=mtd,format=raw,snapshot=on \
    -watchdog-action none -no-reboot \
    -nic user,hostfwd=tcp:127.0.0.1:18445-:443 \
    -display none -monitor none \
    -serial unix:serial.sock,server=on,wait=off,logfile=boot.log
)
```

Once the Unix socket exists, connect from a second terminal and sign in
with the image's test account. Verify the guest version with
`cat /etc/os-release` on OpenBMC. Press Ctrl+] to detach the serial client.

```sh
socat STDIO,raw,echo=0,escape=0x1d "UNIX-CONNECT:$work_dir/serial.sock"
```

### 2. Start the controlled screen and prepare the guest files

In another workstation terminal, run the fixture. Its screen returns a
deterministic framebuffer and its observer reports the input text.

```sh
FIXTURE_BIND_ADDRESS=127.0.0.1 FIXTURE_PORT=15900 FIXTURE_OBSERVE_PORT=18083 \
  uv run --locked --all-extras python -m tests.fixtures.rfb_server
```

From the repository root, build the guest relay. It listens on
`127.0.0.1:5900` **inside the guest** and connects to the workstation
fixture at `10.0.2.2:15900` through QEMU user networking. Create a
test CA and a BMC serving certificate covering `127.0.0.1`, the HTTPS
address used by the harness. Keep the temporary CA and keys in the
work directory.

```sh
CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=6 go build -trimpath \
  -o "$work_dir/ck-relay" tests/firmware/relay/main.go

(
  cd "$work_dir" || exit
  umask 077
  openssl req -x509 -newkey rsa:2048 -nodes -days 5 \
    -subj '/CN=BMC Console Kit Emulator CA' -keyout ca.key -out ca.crt &&
  openssl req -new -newkey rsa:2048 -nodes \
    -subj '/CN=BMC Console Kit Emulated BMC' -keyout bmc.key -out bmc.csr &&
  printf 'subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n' > bmc.ext &&
  openssl x509 -req -in bmc.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
    -days 4 -extfile bmc.ext -out bmc.crt &&
  cat bmc.key bmc.crt > bmc.pem
)
```

### 3. Wire the firmware to the screen

In a workstation terminal, start the two one-shot file transfers below.
They listen only on loopback and each has a three-minute deadline.
Then use the guest serial console to receive the files.

```sh
timeout --foreground 180s socat -u \
  "OPEN:$work_dir/bmc.pem,rdonly" TCP4-LISTEN:18301,bind=127.0.0.1 &
cert_transfer=$!
timeout --foreground 180s socat -u \
  "OPEN:$work_dir/ck-relay,rdonly" TCP4-LISTEN:18302,bind=127.0.0.1 &
relay_transfer=$!
wait "$cert_transfer"
wait "$relay_transfer"
```

Run this block **inside the disposable BMC guest**. The reference layout
uses `bmcweb` for HTTPS and KVM and `obmc-ikvm` for host-facing capture.
The relay stands in for that host-facing service for the duration of the
test. The firmware's normal KVM authentication and WSS handling stay active.

```sh
(
  set -eu
  umask 077
  nc 10.0.2.2 18301 </dev/null > /tmp/ck-server.pem
  nc 10.0.2.2 18302 </dev/null > /tmp/ck-relay
  test -s /tmp/ck-server.pem
  test -s /tmp/ck-relay
  cat /tmp/ck-server.pem > /etc/ssl/certs/https/server.pem
  chmod 600 /etc/ssl/certs/https/server.pem
  if systemctl is-active --quiet obmc-ikvm.service; then
    systemctl stop obmc-ikvm.service
  fi
  chmod 700 /tmp/ck-relay
  /tmp/ck-relay </dev/null > /tmp/ck-relay.log 2>&1 &
  systemctl restart bmcweb
)
```

For a firmware variant that arranges certificates, capture, or its
loopback KVM endpoint differently, use that build's supported
configuration in the guest. Verify the upstream KVM connection reaches
the screen before interpreting a test failure.

### 4. Run the BMC Console Kit test on the workstation

Use the disposable image's Redfish credential files. The files contain
one value each, with no final newline. Run this from the repository root.
The copied profile already matches the Bletchley example ports and
`/kvm/0`. Edit the path or backend if your firmware uses a different
KVM interface.

```sh
credentials_dir=/absolute/path/to/test-credentials
install -d -m 700 "$work_dir/credentials"
install -m 600 "$credentials_dir/username" "$work_dir/credentials/username"
install -m 600 "$credentials_dir/password" "$work_dir/credentials/password"
cp docs/examples/emulator.yaml "$work_dir/emulator.local.yaml"

curl --cacert "$work_dir/ca.crt" --max-time 5 --silent --show-error \
  --output /dev/null --write-out 'Redfish HTTP %{http_code}\n' \
  https://127.0.0.1:18445/redfish/v1/
curl --fail --silent --show-error http://127.0.0.1:18083/text | wc -c

make test-firmware FIRMWARE_PROFILE="$work_dir/emulator.local.yaml"
```

The Redfish response should be HTTP 200, 401, or 403 over verified TLS.
The observer should report zero bytes before the first test. The runner
checks KVM authorization, video, exact input after reconnect, read-only
enforcement, and cleanup, then prints
`{"check": "firmware-rfb", "outcome": "passed"}`. Restart the screen fixture
between runs to clear its text.

## Troubleshoot the emulator and interpret the results

| Symptom | Check |
| --- | --- |
| Guest never reaches login | Compare the board, flash layout, boot medium, and first failure in `boot.log`. |
| HTTPS fails | Check the guest address and forward, then validate the CA and certificate SAN with the profile URL. |
| Redfish works and KVM returns 404 | Check the firmware's KVM build option and documented route. Record KVM as unavailable if this image omits it. |
| KVM connects but no frame arrives | Check the guest capture or relay service, guest loopback port, and the RFB fixture on the workstation. |
| Frame works but no expected input arrives | Check that the observer starts empty, that the host-facing service receives keyboard events, and that writable mode is allowed. |

Record the image SHA-256, board and firmware version, emulator version,
BMC Console Kit revision, backend, and which stages passed, failed, or were
unavailable. Capture the first failed stage and a redacted serial or test
log. This setup exercises the firmware's KVM service with a synthetic
screen and keyboard receiver. Physical video capture, USB HID, and
hardware recovery still need the target hardware.

To finish, stop the serial client, QEMU, and the workstation fixture.
Keep the redacted results and discard the work directory containing the
guest image, test credentials, and keys.
