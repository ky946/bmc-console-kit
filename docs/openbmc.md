# BMC Console Kit with OpenBMC

A KVM-enabled OpenBMC build serves the host screen and accepts keyboard and
mouse input through `bmcweb`. An administrator working on one machine can open
the console directly in the OpenBMC web UI. BMC Console Kit adds a way for a site
portal or operations team to delegate access and manage the console session.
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

Run the [OpenBMC reference test](firmware.md#required-openbmc-reference-test)
to exercise the firmware's own `bmcweb` endpoint in QEMU. Verify TLS trust,
denial of anonymous KVM access, authenticated video, exact input after reconnect,
read-only enforcement and Redfish session cleanup. To use another image, follow
the [firmware emulation guide](firmware-emulation.md).

To check the native Ironic path, point a disposable node at the intended
firmware, obtain a viewer URL through Ironic and exercise it through the site's
proxy. [Graphical validation guide](verification.md)
