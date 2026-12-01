# Console access across sites

The terminal CLI, inventory gateway and native OpenStack proxies provide
access to host serial consoles. The inventory gateway can also serve graphical
consoles through a site portal.

| Access path | What the project provides |
| --- | --- |
| Inventory CLI or portal | A serial WebSocket, an interactive terminal, read-only observers, writer handoff and optional bounded in-memory history. [Inventory configuration](serial.md#inventory-and-site-policy) |
| Native OpenStack | An Ironic serial interface and an optional Nova compute adapter for the existing Nova serial proxy. [OpenStack integration](serial.md) |
| Serial backend | OpenBMC SSH and WebSocket, IPMI SOL, TCP, RFC 2217 and tenant-scoped NICo SSH. [Transport tests](serial-validation.md#transport-checks) |
| Cross-site access | Mutual TLS between gateways and a short-lived identity credential from the site's login service. [TLS configuration and rotation](operator-guide.md#cross-site-gateway-security) |

The hardware-free tests exercise the host UART with emulated OpenBMC firmware.
Physical firmware compatibility and inter-site routing require checks on the
deployment. [Serial tests](serial.md#repeat-the-hardware-free-transport-tests) ·
[Graphical and operator checks](verification.md)

## Encrypted cross-environment access and single sign-on

User authentication belongs to the existing platform or portal. In a Horizon
deployment federated with Keycloak, the user signs in through Keystone WebSSO.
For a native Nova console request, Horizon uses the scoped Keystone token and
Nova authorizes the request and issues the console URL. The native proxy checks
its console token. A BMC Console Kit runtime behind that proxy needs no Keycloak
client registration. [Keystone federation](https://docs.openstack.org/keystone/2026.1/admin/federation/configure_federation.html)
and [Nova remote console access](https://docs.openstack.org/nova/latest/admin/remote-console-access.html).

A portal or CLI that calls the BMC Console Kit API directly uses the existing
site identity credential described below. The destination checks the subject, inventory target and access mode. Serial
sessions also require the current allocation and an unexpired grant. The site's PKI authenticates the gateways
and protects the inter-site connection for both serial and graphical traffic.

```text
                            Existing Keycloak / OIDC provider
                                       ^
                                       | existing login and MFA
                                       |
Browser -- HTTPS/WSS --> Site A portal / OIDC-aware edge
                              |
                              | mTLS + site-signed user credential for Site B
                              v
                         Site B BMC Console Kit API / viewer
                              |
                              | authorized, expiring session
                              v
                         Site B runtime or adapter
                              |
                              +-- verified WSS / SSH --> BMC or NICo SSH Console
                              +-- private site route --> local serial endpoint
```

### What the user sees through a portal calling BMC Console Kit

| Action | Portal behavior |
| --- | --- |
| Sign in to the portal | The portal uses its existing login and MFA policy. For example, a valid Keycloak SSO session can satisfy this step automatically. |
| Click **Enable console** | The portal derives a short-lived signed credential from the authenticated session and calls the destination API over mTLS. The destination verifies the credential and the subject's access to the target and requested mode. For serial sessions it also checks the allocation grant. An authorized user with a valid login normally sees no prompt. A denied permission is reported as access denied. |
| Click **Open console** | The portal obtains a short-lived attach ticket for that user, session UID, and access mode. The viewer presents it through the same-origin portal. The destination checks the current identity and ticket again on WebSocket upgrade. Sharing the viewer link alone grants no access. |
| Reconnect | While the console session and authorization remain valid, the portal obtains a fresh ticket using the existing login. The site's identity provider prompts when interactive login or stronger MFA is required by policy. |
| See a host login prompt | This prompt comes from the target OS over the serial or graphical console. The user signs in to the OS according to that host's own policy. |

The mTLS handshake runs between the Site A edge and Site B gateway. Their
service certificates are provisioned by the operators. Users do not need to
install a personal client certificate for this hop. A certificate failure
blocks the connection even for a signed-in user.
[Keycloak SSO and step-up authentication](https://www.keycloak.org/docs/latest/server_admin/)

**User identity for the BMC Console Kit API.** The trusted site login component
maps its authenticated identity and tenant to a stable BMC Console Kit subject.
It signs the site identity credential with the destination's configured
identity key. Give each destination its own key and cap the credential
lifetime at the portal session deadline. The gateway verifies the signature,
audience, and expiry. Browser attach uses the same-origin secure, HttpOnly
cookie and an Origin check. The CLI supplies the site credential as a bearer
token. The destination issues its own short-lived, session-specific attach
ticket using a separate key. Portal passwords, Keystone tokens, and
identity-provider tokens stay with their respective login flows.
[Site identity contract](deployment.md#integrate-site-identity)

**Encryption and certificates.** Use HTTPS/WSS to the edge and require mTLS
on the inter-site hop for both the API and the stream. The edge verifies the
destination hostname and CA. The destination validates the client certificate
chain and allowed gateway DNS SAN. Issue a distinct certificate for each
gateway, using the site's existing issuer or cert-manager integration. Reuse
the trust-overlap and workload rollout procedure for rotation. A site VPN
can supply private routing. The gateway terminates TLS, so the final transport
depends on the backend. Verify WSS or SSH peers, keep raw TCP console endpoints
within the destination's protected network, and require an encrypted tunnel
if a raw TCP leg must cross a network trust boundary.
[Existing mTLS configuration and rotation](operator-guide.md#cross-site-gateway-security)

**Platform credentials.** Native Ironic and Nova clients continue through
OpenStack's Keystone and console proxy authorization. Test any cross-site
proxy-to-runtime route with its own encryption or site tunnel. For NICo,
the portal identity authorizes access to BMC Console Kit, while the upstream
SSH attachment requires a credential accepted for that tenant instance.
Qualify the site's SSH credential delegation mechanism before offering browser
access. Preserve the private key on the client for the native SSH workflow.
[NICo SSH Console access](https://docs.nvidia.com/infra-controller/documentation/configuration-day-1/ssh-console-setup-and-access)

**Expiry and revocation.** Cap a live stream at the earlier of the user
credential and console session deadlines. The gateway rechecks the inventory
binding, subject and access mode during the stream. Serial checks also cover
the allocation and grant revision. For prompt logout or administrative
revocation, the portal or platform adapter must relay a verified grant withdrawal or close
the affected session. Document and measure the maximum enforcement delay,
including the credential-expiry bound if the notification is lost. Fail closed
when a configured serial grant expires.

### Verify a cross-site deployment

1. Use separate edge and destination namespaces, distinct gateway certificates,
   a portal using its existing login, and a disposable serial target.
   Configure the portal to issue the destination's site-signed credential.
   Exercise the native Horizon/Nova flow separately using the cloud's
   configured Keystone login. Record the portal and certificate issuer used.
2. Sign in once, enable a console, open the viewer, and reconnect with a fresh
   ticket through the edge. Check for a single interactive login across these
   actions with a valid SSO session. Exercise both serial and graphical
   consoles. Confirm that a different signed-in user cannot reuse the link
   and that wrong-site and wrong-tenant requests fail.
3. Exercise expired credentials, the wrong signing key or audience, a trusted gateway
   without a user token, and a signed-in user behind an untrusted gateway.
   Check both API and viewer listeners for rejection of plaintext, missing
   client certificates, and incorrect peer names. Verify the edge rejects an
   untrusted destination certificate. Check that backend addresses and
   credentials stay within the destination site.
4. While typing on a disposable serial target, expire the session, revoke the
   user's grant, and reassign the target in separate runs. Measure the time
   until forwarding stops. Verify the old ticket cannot reattach.
5. Rotate gateway certificates independently of the portal login. Verify
   new connections during trust overlap and rejection of retired credentials.
   Record how existing streams drain or close. Qualify actual routing and
   certificate trust between physical sites as a deployment check.
