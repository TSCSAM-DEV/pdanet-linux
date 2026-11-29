#!/usr/bin/env python3
"""Prove the /2 route quarters beat every default route a VPN installs.

The card does not install ``default``.  It installs four ``/2`` routes,
because a VPN defeats a default route in two different ways and only one of
them was covered by the old /1 pair:

*Policy routing.*  WireGuard and WARP install

    218: from all lookup main suppress_prefixlength 0

and ``suppress_prefixlength 0`` hides exactly the prefix-length-0 route --
the default route -- so a default into the card is skipped no matter what
metric it has.

*``redirect-gateway def1``.*  OpenVPN leaves the default route alone and adds
``0.0.0.0/1`` plus ``128.0.0.0/1`` at metric 0.  A card installing the same
two prefixes at a worse metric loses the tie on metric.  This is the case
that made a real session fail: the machine had an OpenVPN tunnel up with its
own def1 pair, and the card's /1 pair never carried a packet.

Four /2 routes are longer than a /1 and are not suppressed, so prefix length
decides in the card's favour before metric is ever read.  Measured here, in a
throwaway network namespace:

    unshare -Urn python3 -I tools/test_route_quarters.py

Nothing on the host is touched, and no privileges beyond the namespace are
needed.
"""

from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASSED = 0
FAILED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")


def ip(*args: str) -> tuple[int, str]:
    proc = subprocess.run(["ip", *args], capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def dev_for(destination: str) -> str | None:
    """The device the kernel would use, the same way tun.route_device asks."""
    code, out = ip("-4", "route", "get", destination)
    if code != 0:
        return None
    fields = out.split()
    if "dev" not in fields:
        return None
    return fields[fields.index("dev") + 1]


def add_quarters(device: str, metric: int) -> None:
    for route in QUARTERS:
        ip("route", "add", route, "dev", device, "metric", str(metric))


def remove_quarters(device: str) -> None:
    for route in QUARTERS:
        ip("route", "del", route, "dev", device)


def main() -> int:
    if os.geteuid() != 0:
        # Inside `unshare -Ur` the mapped uid is 0; if this runs as the real
        # user it is outside a namespace and would touch the host.
        print("run inside a network namespace: "
              "unshare -Urn python3 -I tools/test_route_quarters.py")
        return 2

    from pdanet_linux.core.tun import DEFAULT_ROUTE_QUARTERS

    global QUARTERS
    QUARTERS = DEFAULT_ROUTE_QUARTERS

    check("the quarters cover the whole IPv4 space",
          DEFAULT_ROUTE_QUARTERS
          == ("0.0.0.0/2", "64.0.0.0/2", "128.0.0.0/2", "192.0.0.0/2"),
          str(DEFAULT_ROUTE_QUARTERS))

    for name in ("vpn", "card"):
        ip("link", "add", name, "type", "dummy")
        ip("link", "set", name, "up")
        ip("addr", "add", "10.9.0.1/24", "dev", name)

    print("\n[OpenVPN's redirect-gateway def1 owns everything]")
    ip("route", "add", "0.0.0.0/1", "dev", "vpn", "metric", "0")
    ip("route", "add", "128.0.0.0/1", "dev", "vpn", "metric", "0")
    check("1.1.1.1 goes to the vpn", dev_for("1.1.1.1") == "vpn",
          str(dev_for("1.1.1.1")))
    check("8.8.8.8 goes to the vpn", dev_for("8.8.8.8") == "vpn",
          str(dev_for("8.8.8.8")))

    print("\n[the /1 pair, the old design, loses the tie on metric]")
    for route in ("0.0.0.0/1", "128.0.0.0/1"):
        # A different metric lets the route exist, but the kernel compares
        # metric at equal prefix length, so the VPN's metric 0 wins every
        # lookup.  This is exactly what a card with the /1 pair did on a
        # machine running OpenVPN with redirect-gateway def1.
        code, out = ip("route", "add", route, "dev", "card", "metric", "1")
        check(f"{route} can exist beside def1", code == 0, out.strip())
    for destination in ("1.1.1.1", "8.8.8.8"):
        got = dev_for(destination)
        check(f"{destination} still goes to the vpn, not the card", got == "vpn",
              str(got))
    for route in ("0.0.0.0/1", "128.0.0.0/1"):
        ip("route", "del", route, "dev", "card")

    print("\n[the /2 quarters at a *worse* metric still win]")
    add_quarters("card", 50)
    for destination in ("1.1.1.1", "8.8.8.8", "203.0.113.1", "198.18.0.52",
                        "172.16.0.1", "100.64.0.1"):
        got = dev_for(destination)
        check(f"{destination} goes to the card", got == "card", str(got))

    print("\n[and behind WireGuard's policy rules as well]")
    ip("route", "add", "default", "dev", "vpn", "table", "51820")
    check("the first rule was installed",
          ip("rule", "add", "priority", "218", "from", "all", "lookup", "main",
             "suppress_prefixlength", "0")[0] == 0)
    check("the second rule was installed",
          ip("rule", "add", "priority", "219", "not", "from", "all", "fwmark",
             "0xca6c", "lookup", "51820")[0] == 0)
    for destination in ("1.1.1.1", "203.0.113.1", "198.18.0.52"):
        got = dev_for(destination)
        check(f"{destination} still goes to the card", got == "card", str(got))

    print("\n[what a plain default route would have done]")
    remove_quarters("card")
    ip("route", "replace", "default", "dev", "card", "metric", "5")
    suppressed = dev_for("1.1.1.1")
    check("a default route at metric 5 is suppressed by rule 218",
          suppressed != "card", str(suppressed))
    check("it falls through to the VPN table", suppressed == "vpn",
          str(suppressed))

    print(f"\nROUTE QUARTERS: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
