#!/usr/bin/env python3
"""Say exactly which layer is broken, without changing anything.

The complaint this answers is "the browser works but the terminal has no
internet".  That sentence has several very different causes, and they are
indistinguishable by eye:

* ``ping`` never works at all -- ICMP is not carried by the phone protocol,
  so a terminal user who tests with ``ping`` sees silence and concludes there
  is no internet while everything else is fine;
* a browser using DNS-over-HTTPS works even when plain UDP DNS is broken,
  because DoH is ordinary TCP through the tunnel;
* a VPN (WireGuard, WARP) left connected owns the default route, so the card
  carries nothing while the browser still works -- through the VPN;
* name resolution answers with a fake-IP placeholder the phone cannot dial.

This tool performs only reads and outbound connections.  It creates no device,
adds no route, and changes no setting, so it is safe to run at any time.

    python3 tools/diagnose.py [--json]
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time

#: ``realpath``, not ``abspath``: the installed copy sits at
#: /usr/lib/pdanet-linux/tools/diagnose.py, and resolving the link first keeps
#: the walk-up correct even when the file is reached through a symlink.
ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, ROOT)

from pdanet_linux.core.tun import (  # noqa: E402
    DEFAULT_IFACE,
    FAKEIP_POOLS,
    owns_default_route,
    route_devices,
)

IFACE = DEFAULT_IFACE
#: A literal address, so the TCP test needs no DNS.  1.1.1.1 is anycast and
#: answers on 443 everywhere, which makes it a fair probe for "is anything
#: leaving this machine on TCP".
PROBE_HOST = "1.1.1.1"
PROBE_PORTS = (443, 80)
#: Names used for the resolver test.  A well-known name and the phone's own
#: DNS server, so a fake answer is recognisable.
PROBE_NAME = "example.com"

RESULT: dict[str, object] = {}


def run(*args: str, timeout: float = 10.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def say(line: str = "") -> None:
    """Print a line, treating a closed pipe as "the reader has seen enough".

    ``pdanet-diagnose | head`` closes the pipe after a few lines.  Python
    turns that into BrokenPipeError, and the traceback would be the last thing
    the user sees from a tool whose whole purpose is a calm explanation.
    """
    try:
        print(line, flush=True)
    except BrokenPipeError:
        # Keep the interpreter from complaining again while flushing stdout
        # at exit: point the descriptor at /dev/null and leave quietly.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise SystemExit(0)


def section(title: str) -> None:
    say()
    say(f"== {title} " + "=" * max(0, 58 - len(title)))


def default_routes() -> list[tuple[int, str, bool]]:
    """Return (metric, device, is_ours) for every IPv4 default route."""
    code, out = run("ip", "-4", "route", "show", "default")
    if code != 0:
        return []
    found = []
    for line in out.splitlines():
        fields = line.split()
        if "default" not in fields:
            continue
        metric = 0
        if "metric" in fields:
            try:
                metric = int(fields[fields.index("metric") + 1])
            except (IndexError, ValueError):
                metric = 0
        device = ""
        if "dev" in fields:
            try:
                device = fields[fields.index("dev") + 1]
            except IndexError:
                device = ""
        found.append((metric, device, device == IFACE))
    return sorted(found)


def check_card() -> bool:
    section("the network card")
    code, out = run("ip", "-4", "-brief", "addr", "show", IFACE)
    present = code == 0 and out.strip() != ""
    say(f"  {IFACE}: {'present' if present else 'NOT PRESENT'}")
    if present:
        say(f"    {out.strip()}")
    RESULT["card_present"] = present

    code, out = run("nmcli", "-g", "GENERAL.STATE", "device", "show", IFACE)
    if code == 0 and out.strip():
        say(f"  NetworkManager state: {out.strip()}")

    code, out = run("nmcli", "-g", "connection.id,connection.type",
                    "connection", "show", "pdanet")
    if code == 0 and out.strip():
        say(f"  connection 'pdanet': {' / '.join(out.strip().split(chr(58)))}")
    else:
        say("  connection 'pdanet': absent")
    return present


def check_routing(card_present: bool) -> None:
    section("routing")
    routes = default_routes()
    if not routes:
        say("  no IPv4 default route at all")
        RESULT["default_route"] = None
        RESULT["card_owns_route"] = False
        return

    for metric, device, ours in routes:
        marker = "  <- the card" if ours else ""
        say(f"  default via {device or '?'} metric {metric}{marker}")
    best_metric, best_device, _ours = routes[0]
    say(f"  the kernel would use: {best_device or '?'} (metric {best_metric})")

    owns = owns_default_route(IFACE)
    RESULT["default_route"] = best_device
    RESULT["card_owns_route"] = owns

    # The metric does not decide this when policy routing is present.  Ask
    # the kernel where a real packet would go, so the sentence names the
    # device that is actually winning instead of merely the lowest metric.
    devices = route_devices()
    escaping = sorted({dev for dev in devices.values() if dev and dev != IFACE})
    probes = ", ".join(f"{dest} -> {dev or 'no route'}"
                       for dest, dev in devices.items())
    if owns:
        say(f"  kernel probe: {probes}")
        say("  verdict: the card is the route traffic takes -- correct")
        return
    if escaping:
        say(f"  kernel probe: {probes}")
        RESULT["escaping_devices"] = escaping
        say(f"  verdict: traffic goes to {', '.join(escaping)}, not the card.")
        if not card_present:
            say("           The card does not exist right now, so that device is")
            say("           simply the machine's normal internet. Connect first.")
        else:
            say("           The card exists, so its /1 routes should have taken")
            say("           this traffic. Something more specific is claiming")
            say("           it: a VPN, or a route added by another tunnel.")
            say("           Check with: ip rule show / ip -4 route get 1.1.1.1")
        return
    if not card_present:
        say("  verdict: the card does not exist right now. Connect first, then")
        say("           run this again.")
    else:
        say("  verdict: the card owns no route at all. Traffic is not going")
        say("           through the tunnel. Connect again to reinstall the")
        say("           routes.")


def check_dns(card_present: bool) -> None:
    section("name resolution (what the terminal uses)")
    try:
        infos = socket.getaddrinfo(PROBE_NAME, 80, socket.AF_INET)
        addresses = sorted({info[4][0] for info in infos})
    except OSError as exc:
        say(f"  {PROBE_NAME}: FAILED ({exc})")
        RESULT["dns"] = None
        say("  verdict: the system resolver cannot answer. A browser using")
        say("           its own DNS-over-HTTPS would still work, which is")
        say("           exactly the 'browser works, terminal does not' split.")
        return

    say(f"  {PROBE_NAME} -> {', '.join(addresses)}")
    RESULT["dns"] = addresses
    fake = [a for a in addresses if is_fake_ip(a)]
    if not fake:
        say("  verdict: a real address, so the answer is dialable")
        return

    # A 198.18.x.x answer has two very different meanings, and telling them
    # apart is the whole point of this check.
    #
    # When the card is up and owns the route, the tunnel's own ``mapdns``
    # answers every name from 198.18.0.0/16 on purpose: it turns the name into
    # a placeholder, and the TUN translates that placeholder back into the real
    # destination when the connection reaches it.  That is how DNS crosses a
    # TCP-only link at all, so the address is correct and dialable.
    #
    # When the card is absent or is not the route, the same-looking answer comes
    # from somebody else's fake-IP proxy (xray, sing-box, clash, mihomo), and
    # that placeholder names nothing the phone could dial.
    owns = bool(RESULT.get("card_owns_route"))
    if card_present and owns:
        say("  note: this range is the tunnel's own mapped-DNS placeholder.")
        say("        The card turns it back into the real destination, so this")
        say("        is correct and dialable. It is not a fake-IP proxy.")
        RESULT["dns_mapped"] = True
        return

    say(f"  WARNING: {', '.join(fake)} is inside a fake-IP pool.")
    if not card_present:
        say("           The card does not exist right now, so this answer came")
        say("           from another resolver -- most likely a fake-IP proxy")
        say("           (xray, sing-box, clash, mihomo). It is not dialable, but")
        say("           it also has nothing to do with this program. Connect")
        say("           first, then run this again.")
    else:
        say("           The card exists but is not the route, so this answer did")
        say("           not come from the tunnel's own mapdns. The phone cannot")
        say("           dial that address; connections to it never reach the")
        say("           tunnel. That is the classic 'resolves but never connects'.")


def is_fake_ip(address: str) -> bool:
    import ipaddress

    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    for pool in FAKEIP_POOLS:
        if ip in ipaddress.IPv4Network(pool):
            return True
    return ip in ipaddress.IPv4Network("198.18.0.0/16")


def check_tcp(card_present: bool) -> None:
    section("TCP to a literal address (no DNS involved)")
    for port in PROBE_PORTS:
        start = time.monotonic()
        try:
            sock = socket.create_connection((PROBE_HOST, port), timeout=8)
        except OSError as exc:
            say(f"  {PROBE_HOST}:{port}  FAILED  ({exc})")
            continue
        elapsed = (time.monotonic() - start) * 1000
        sock.close()
        say(f"  {PROBE_HOST}:{port}  connected in {elapsed:.0f} ms")
        RESULT["tcp"] = True
        if not card_present:
            # An ordinary connection succeeds whenever the machine has *any*
            # internet.  Saying "the tunnel works" here would be a lie, and it
            # is the exact lie a user in this state needs to be spared: they
            # would read it as "PdaNet is fine" while it is not connected.
            say("  verdict: this machine has internet, but not through the")
            say("           card -- the card does not exist right now, so this")
            say("           connection took the ordinary route. Connect first.")
        else:
            say("  verdict: TCP leaves this machine. The tunnel path is working")
            say("           for applications that use TCP -- which is nearly all.")
        return
    RESULT["tcp"] = False
    say("  verdict: no outbound TCP either. Either the card is not the")
    say("           default route, or the tunnel is not carrying traffic.")


def explain_icmp() -> None:
    section("why ping does not work")
    say("  The phone's protocol carries TCP streams and nothing else: the app")
    say("  on the phone opens an ordinary socket per connection, and there is")
    say("  no ICMP channel to open. UDP and ICMP exist only in the app's")
    say("  raw-IP mode, which is a different protocol this client never asks")
    say("  for, so no routing change can make ping answer.")
    say("")
    say("  So 'ping 8.8.8.8' printing one line and then nothing is the")
    say("  expected behaviour of a working tunnel. It is not a symptom.")
    say("")
    say("  For reachability and latency, ask the question in TCP:")
    say("      pdanet-ping example.com          # ping's job, over TCP")
    say("      pdanet-ping -c 5 1.1.1.1 80")
    say("")
    say("  Or use any ordinary TCP tool:")
    say("      curl -sS -o /dev/null -w '%{http_code}\\n' https://example.com")
    say("      getent hosts example.com")


def main() -> int:
    as_json = "--json" in sys.argv

    if not as_json:
        say("PdaNet diagnostics -- read-only, changes nothing")

    present = check_card()
    check_routing(present)
    check_dns(present)
    check_tcp(present)

    if not as_json:
        explain_icmp()

        section("summary")
        owns = RESULT.get("card_owns_route")
        tcp = RESULT.get("tcp")
        dns = RESULT.get("dns")
        if not present:
            say("  The card does not exist, so the app is not connected right")
            say("  now. Connect first, then run this again.")
        elif owns and tcp and dns:
            say("  Everything that can work is working. If a terminal program")
            say("  still feels offline, it is either ping (see above) or a")
            say("  program with its own proxy setting.")
        elif owns and tcp and not dns:
            say("  Traffic is fine but name resolution is not: fix DNS first.")
        elif not owns:
            escaping = RESULT.get("escaping_devices") or []
            if escaping:
                say(f"  {', '.join(escaping)} is taking the traffic that should")
                say("  use the card. Reconnect in the app so the card's routes")
                say("  are installed again; if that does not help, another")
                say("  tunnel has a more specific route or policy rule.")
            else:
                say("  The card is not the route traffic takes. That is the cause.")
        else:
            say("  The card owns the route but TCP does not leave. Check the")
            say("  app's log at ~/.cache/pdanet-linux/tunnel.log")
    else:
        print(json.dumps(RESULT, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
