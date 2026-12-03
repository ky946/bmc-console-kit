<!--
Copyright (c) 2026 WISTRON, Inc.
SPDX-License-Identifier: Apache-2.0
-->

# BMC Console Kit with OpenBMC

A KVM-enabled OpenBMC build serves the host screen and accepts keyboard and
mouse input through `bmcweb`. BMC Console Kit lets a portal or operations
team delegate that console using site identity and manage when the session
opens and closes.
[OpenBMC bmcweb features](https://github.com/openbmc/bmcweb/blob/master/README.md#features)

## Operations use cases

- **Inspect a stuck boot.** A support engineer can use a read-only console to
  see where the machine stopped. Once that session closes, an authorized
  operator can open a writable session to interact with the boot screen.
- **Delegate access without sharing BMC credentials.** A portal can use
  site identity and inventory policy to grant access to an approved machine.
  The browser receives a short-lived attach ticket and opens stock noVNC.
  BMC Console Kit's runtime keeps the BMC credentials server-side and enforces
  the session's input mode.
- **Manage the session through an API.** A portal can open a console, show
  its status, and request closure. The runtime enforces a separate session
  deadline. The API reports `Closed` after runtime cleanup is confirmed.

The OpenBMC backend creates a Redfish session, opens the authenticated KVM
WebSocket over TLS, and deletes the Redfish session during cleanup.
[Console API and deployment](deployment.md#general-consoles)

## Verification

Run the reference test against the firmware's own `bmcweb` endpoint in QEMU.
Check TLS trust, rejection of anonymous KVM access, authenticated video,
exact input after reconnect, read-only enforcement, and Redfish session
cleanup. [OpenBMC reference test](firmware.md#required-openbmc-reference-test)
and [emulation with your own image](firmware-emulation.md)

For native Ironic, configure a test node with the intended BMC and firmware.
Obtain a viewer URL through Ironic and check the session through your proxy.
[Graphical validation guide](verification.md)
