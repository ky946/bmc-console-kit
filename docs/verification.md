# Validate graphical consoles

Use a disposable target with a known screen and an input observer. Run
`make test-unit` from the repository root. Use the checks below for the
interfaces your deployment exposes.

## Browser and firmware

1. Start the [Compose fixture](firmware.md#fixture-smoke-test) and open the
   stock noVNC viewer. Check the first framebuffer against the fixture and
   send the test string once. Reconnect and check the target's text for
   missing or repeated input.
2. Open a read-only session. Confirm the screen updates while keyboard and
   pointer input leave the target unchanged.
3. Run the [OpenBMC reference test](firmware.md#required-openbmc-reference-test)
   to exercise TLS trust, Redfish login, KVM and logout against firmware.
   For another firmware build, follow the [firmware profile procedure](firmware.md#other-firmware).
   Check pre-OS display, input and disconnect on the intended hardware
   whenever those behaviors depend on the host's video or input devices.

Use the [Kubernetes deployment guide](deployment.md) to open the same fixture
through the inventory gateway or Ironic proxy. Confirm cleanup after close.
