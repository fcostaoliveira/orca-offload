# Minimal Tailscale setup for Orca Offload

Tailscale provides a network path between the source and destination computers.
Orca pairing provides access to the destination runtime; Offload then uses that
saved pairing. This connects the Orca apps, not the public `orca.dev` website.
An existing reachable LAN connection also works; Tailscale is optional.

## Install and connect

Install Tailscale on both computers and sign in to the same tailnet. On Linux,
the [official installer](https://tailscale.com/download/linux) is:

```sh
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

Complete the browser sign-in printed by `up`. The installer may request sudo;
enter passwords in your own terminal. On macOS, use the
[Tailscale app](https://tailscale.com/download/mac) and connect there.
Run these commands in a normal terminal without an agent-specific `!` prefix.

For a Linux client that should retain its existing DNS and ordinary internet
route, use:

```sh
sudo tailscale set --accept-dns=false --accept-routes=false --exit-node=
tailscale status
tailscale ip -4
```

These settings decline Tailscale DNS configuration and advertised subnet routes,
and clear any selected exit node. They **do not restrict traffic to Orca, one
peer, or one port**. Other permitted tailnet destinations remain accessible.
Do not enable Tailscale SSH, subnet routing, or an exit node just for Offload.
See the [CLI reference](https://tailscale.com/docs/reference/tailscale-cli).

Use the destination's address from `tailscale ip -4` or the Tailscale app.
With Tailscale DNS disabled, ordinary apps may not resolve MagicDNS names;
using the numeric address in Orca avoids that dependency.

## Check the route before pairing

Replace `DESTINATION_TAILSCALE_IP` below with the address reported on the other
computer. Replace port `6768` if its Orca access link uses another port.

```sh
tailscale ping DESTINATION_TAILSCALE_IP
nc -vz -w 5 DESTINATION_TAILSCALE_IP 6768
```

`tailscale ping` checks the Tailscale path; it does not prove that the Orca TCP
listener is reachable. The `nc` check tests that port. Keep Orca running on the
destination. A `direct` result is a direct peer path; a Tailscale DERP relay
result can also work and is separate from Orca Mobile's Relay service.

On Linux, also check normal DNS and the selected peer route:

```sh
getent ahosts example.com
ip route get DESTINATION_TAILSCALE_IP
```

The destination's Tailscale IPv4 route should use `tailscale0`. If it instead
uses another VPN or resolves to `local ... dev lo`, fix the address/routing
conflict before creating a new Orca access link.

On the destination, open **Settings → Remote Orca Servers → Share this computer**
and create a link using its verified reachable address. Add that link on the
source. Keep access links and login URLs out of screenshots and bug reports.
Then complete [Offload pairing](PAIRING.md#setup-without-ssh), including
`orca-offload pair DESTINATION_ID ABS_RECEIVER_DIRECTORY`. In v0.2.0, merely
adding the Orca server does not switch Offload's `setup` out of its SSH picker.

## When Twingate is also installed

Twingate and Tailscale can overlap in CGNAT address space. DNS configuration,
routes, and firewall rules can each cause conflicts; disabling Tailscale DNS
alone does not resolve every case. See
[Twingate's incompatibility notes](https://help.twingate.com/articles/5946128544-known-incompatibility-overview)
and [Tailscale's other-VPN guidance](https://tailscale.com/docs/reference/faq/other-vpns).

In our reported setup, Twingate owned `sdwan0` with `100.96.0.2`, while Orca
displayed that address as **Tailscale**. Orca 1.4.283 classified the whole
`100.64.0.0/10` range that way. Verify the address in Tailscale itself rather
than relying on the Orca label. See [Orca issue #53743](https://github.com/stablyai/orca/issues/53743).

We also observed public name resolution hanging while Tailscale was enabled
and recovering after `tailscale down`. Twingate's configured DNS servers were
in CGNAT space. Tailscale's default Linux firewall rules drop packets sourced
from that range when they arrive outside `tailscale0`, so dropped DNS replies
are a plausible explanation. **The exact drop rule was not confirmed in that
incident**, and recovery after disconnecting does not prove the mechanism.

### Optional Linux firewall coexistence workaround

Keep Tailscale's default firewall management unless a conflict calls for a
change. If you have diagnosed this interaction and will manage the host firewall
yourself, the Linux coexistence profile is:

```sh
sudo tailscale set --netfilter-mode=off --accept-dns=false --accept-routes=false --exit-node=
sudo tailscale up
```

`off` stops Tailscale managing iptables/nftables rules; it does not disable the
host firewall. You take responsibility for required allow rules and anti-spoofing
rules. This is a Linux option, not a macOS setup step. Review
[Tailscale's netfilter modes](https://tailscale.com/docs/reference/netfilter-modes),
including narrower alternatives, before adopting it.

Check public and corporate DNS, `tailscale ping`, the peer route, and the Orca TCP
port again. An overlapping peer route can remain broken even with netfilter off.
Coordinate persistent conflicts with your VPN administrator.

For a default-deny-inbound UFW configuration, an outbound Orca connection normally
uses existing established-connection rules for replies. Do not assume inbound
access is either allowed or blocked without inspecting the actual firewall. If
a **Linux receiving host** needs a rule, scope it to the sending peer and Orca's
port instead of allowing everything on `tailscale0`:

```sh
sudo ufw allow in on tailscale0 proto tcp from SOURCE_TAILSCALE_IP to any port 6768
```

Replace the placeholder first; run this on the receiving Linux host only when
its policy requires it. This TCP rule alone does not configure Tailscale's UDP
transport. Review that separately when managing the firewall manually.

For an actual source-to-destination, Orca-port-only restriction, configure the
[tailnet access policy](https://tailscale.com/docs/features/access-control)
and account for any broader existing grants. The client preferences above do
not implement that restriction or isolate applications.

## Turn connectivity off and on

```sh
sudo tailscale down
sudo tailscale up
```

`down` disconnects Tailscale for this computer, including non-Orca traffic;
`up` reconnects using saved preferences. There is no `tailscale stop` command.
To return firewall management to Tailscale on Linux, use
`sudo tailscale set --netfilter-mode=on`; this may reintroduce a diagnosed
CGNAT conflict. Record prior DNS/routing/firewall preferences before changing
an existing installation, and restore the values appropriate to that network.

This guide documents configuration; Offload does not change VPN, DNS, or
firewall settings automatically. Successful network checks do not replace
`orca-offload doctor --paired` or resolve receiver/CLI compatibility errors.
