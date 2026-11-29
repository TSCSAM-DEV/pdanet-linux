#!/usr/bin/env python3
"""Test the NetworkManager path without a running NetworkManager.

The properties that matter and are easy to regress:

* the connection is created **without** a default route and **without** DNS,
  because a default route into a TUN device that nothing reads takes the
  desktop offline -- this actually happened during development,
* routing is applied only through ``device reapply``, which updates the live
  device; re-activating would recreate the device and orphan the descriptor
  the tunnel is reading from,
* teardown removes the connection, and therefore the device,
* failures clean up rather than leaving a half-configured connection behind.

``nmcli`` is replaced by a fake, so this suite touches nothing.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pdanet_linux.core import nm  # noqa: E402
from pdanet_linux.core.tun import TunConfig  # noqa: E402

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


class FakeNmcli:
    """Records every nmcli invocation and answers like the real tool."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.connection_exists = False
        self.fail_on: str | None = None

    def __call__(self, *args: str, timeout: float = 30.0):
        self.calls.append(tuple(args))

        if self.fail_on and self.fail_on in args:
            return 1, f"fake failure for {self.fail_on}"

        # connection show <name>, also reached as -g <fields> connection show
        if "show" in args and "connection" in args:
            if self.connection_exists:
                return 0, "tun\npdtun0\n"
            return 10, "Error: unknown connection"

        if args[:2] == ("connection", "add"):
            self.connection_exists = True
            return 0, "Connection added"
        if args[:2] == ("connection", "up"):
            self.connection_exists = True
            return 0, "Connection activated"
        if args[:2] == ("connection", "down"):
            return 0, "Connection deactivated"
        if args[:2] == ("connection", "delete"):
            self.connection_exists = False
            return 0, "Connection deleted"
        if args[:2] == ("connection", "modify"):
            return 0, "Connection modified"
        if args[:2] == ("device", "reapply"):
            return 0, "Reapplied"
        if args[:3] == ("-t", "-f", "RUNNING"):
            return 0, "running\n"
        return 0, ""

    # -- helpers for assertions ------------------------------------------

    def find(self, *prefix: str) -> tuple[str, ...] | None:
        for call in self.calls:
            if call[: len(prefix)] == prefix:
                return call
        return None

    def all_with(self, *prefix: str) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[: len(prefix)] == prefix]


def install_fake() -> FakeNmcli:
    fake = FakeNmcli()
    nm.run_nmcli = fake  # type: ignore[assignment]
    nm.shutil.which = lambda name: "/usr/bin/nmcli"  # type: ignore[assignment]
    return fake


def restore(fake: FakeNmcli) -> None:
    import shutil as real_shutil

    nm.shutil.which = real_shutil.which  # type: ignore[assignment]


def test_available() -> None:
    print("\n[availability]")
    fake = install_fake()
    check("available when nmcli answers", nm.available() is True)
    restore(fake)


def test_create_is_inert() -> None:
    print("\n[create is inert]")
    fake = install_fake()
    config = TunConfig()
    tun = nm.NmTun(config)
    tun.create()

    add = fake.find("connection", "add")
    check("connection was added", add is not None)
    if add is None:
        return
    joined = " ".join(add)

    check("never-default is yes while creating", "ipv4.never-default yes" in joined,
          joined)
    check("no default route is installed", "0.0.0.0/0" not in joined, joined)
    check("no DNS is set while creating", "ipv4.dns" not in joined, joined)
    check("address is 192.0.2.1/24", "192.0.2.1/24" in joined, joined)
    check("connection is owned by the user",
          "connection.permissions user:" in joined, joined)
    check("connection does not autoconnect",
          "connection.autoconnect no" in joined, joined)
    check("no password helper is used",
          not any("pkexec" in c or "sudo" in c for c in map(" ".join, fake.calls)))

    check("connection was brought up", fake.find("connection", "up") is not None)
    check("no reapply during creation",
          fake.find("device", "reapply") is None)


def test_routing_after_tunnel() -> None:
    print("\n[routing applied in place]")
    fake = install_fake()
    config = TunConfig()
    tun = nm.NmTun(config)
    tun.create()
    tun.activate_routing()

    modify = fake.find("connection", "modify")
    check("connection was modified", modify is not None)
    if modify is None:
        return
    joined = " ".join(modify)

    check("default route is now allowed", "ipv4.never-default no" in joined, joined)
    # A default route is defeated twice over: a policy-routing VPN hides it
    # with `suppress_prefixlength 0`, and OpenVPN's `redirect-gateway def1`
    # beats it with /1 halves at metric 0.  The card asks for four /2
    # quarters, which are suppressed by neither and are longer than a /1, so
    # prefix length decides for the card before metric is read.
    check("the first /2 quarter goes through the card", "0.0.0.0/2" in joined, joined)
    check("the second /2 quarter goes through the card", "64.0.0.0/2" in joined, joined)
    check("the third /2 quarter goes through the card", "128.0.0.0/2" in joined, joined)
    check("the fourth /2 quarter goes through the card", "192.0.0.0/2" in joined, joined)
    check("no plain default route is installed", "0.0.0.0/0" not in joined, joined)
    check("DNS resolver is routed too", "1.1.1.1/32" in joined, joined)
    check("the mapped-DNS range is routed too", "198.18.0.0/16" in joined, joined)
    check("DNS is set", "ipv4.dns 1.1.1.1" in joined, joined)
    check("DNS is a default-route domain", "ipv4.dns-search ~." in joined, joined)

    check("device was reapplied, not re-activated",
          fake.find("device", "reapply") is not None)
    ups = fake.all_with("connection", "up")
    check("connection was activated exactly once", len(ups) == 1, str(len(ups)))


def test_delete() -> None:
    print("\n[teardown]")
    fake = install_fake()
    tun = nm.NmTun(TunConfig())
    tun.create()
    tun.delete()

    check("connection was deleted", fake.find("connection", "delete") is not None)
    check("connection is gone", fake.connection_exists is False)

    deletes_before = len(fake.all_with("connection", "delete"))
    tun.delete()
    check("deleting twice issues no second delete",
          len(fake.all_with("connection", "delete")) == deletes_before,
          str(deletes_before))


def test_failures_clean_up() -> None:
    print("\n[failure handling]")
    fake = install_fake()
    fake.fail_on = "up"
    tun = nm.NmTun(TunConfig())
    try:
        tun.create()
    except nm.NmError as exc:
        check("activation failure is reported", "network card" in str(exc), str(exc))
    else:
        check("activation failure is reported", False, "no exception")
    check("the half-made connection was deleted",
          fake.find("connection", "delete") is not None)
    fake.fail_on = None

    fake = install_fake()
    fake.fail_on = "reapply"
    tun = nm.NmTun(TunConfig())
    tun.create()
    try:
        tun.activate_routing()
    except nm.NmError as exc:
        check("reapply failure is reported", "routing" in str(exc), str(exc))
    else:
        check("reapply failure is reported", False, "no exception")


def test_existing_connection_check() -> None:
    print("\n[connection identity]")
    fake = install_fake()
    fake.connection_exists = True
    tun = nm.NmTun(TunConfig())

    nm.run_nmcli = lambda *a, **k: (0, "tun\npdtun0\n")  # type: ignore[assignment]
    check("a tun connection on our interface counts as ours", tun.exists() is True)

    nm.run_nmcli = lambda *a, **k: (0, "802-3-ethernet\npdtun0\n")  # type: ignore
    check("a different type is not ours", tun.exists() is False)

    nm.run_nmcli = lambda *a, **k: (0, "tun\nother0\n")  # type: ignore
    check("a different interface is not ours", tun.exists() is False)

    nm.run_nmcli = lambda *a, **k: (10, "unknown")  # type: ignore
    check("a missing connection is not ours", tun.exists() is False)


def test_name_collision() -> None:
    print("\n[foreign connection with our name]")
    fake = install_fake()
    # A connection of a different type owns the name; it is not ours to delete.
    nm.run_nmcli = lambda *a, **k: (
        (0, "802-3-ethernet\npdtun0\n")
        if ("show" in a and "connection" in a)
        else (0, "")
    )  # type: ignore[assignment]

    tun = nm.NmTun(TunConfig())
    try:
        tun.create()
    except nm.NmError as exc:
        check("a foreign connection is not clobbered",
              "already exists" in str(exc), str(exc))
    else:
        check("a foreign connection is not clobbered", False, "no exception")
    restore(fake)


def test_netmask() -> None:
    print("\n[netmask]")
    check("/24", nm._netmask_to_prefix("255.255.255.0") == 24)
    check("/16", nm._netmask_to_prefix("255.255.0.0") == 16)
    check("/8", nm._netmask_to_prefix("255.0.0.0") == 8)
    try:
        nm._netmask_to_prefix("nonsense")
    except nm.NmError:
        check("bad netmask is rejected", True)
    else:
        check("bad netmask is rejected", False)


def test_route_metric() -> None:
    print("\n[route metric versus whatever already owns the default route]")
    import subprocess

    from pdanet_linux.core.tun import choose_route_metric

    real_run = subprocess.run
    cases = [
        ("empty table", "", 5),
        ("dhcp route at metric 600",
         "default via 192.168.1.1 dev wlan0 proto dhcp metric 600\n", 599),
        ("vpn at metric 1", "default dev xray_tun metric 1\n", 1),
        ("vpn at metric 100", "default dev tun0 metric 100\n", 99),
        ("vpn at metric 50", "default dev tun0 metric 50\n", 49),
        ("two routes, the better one counts",
         "default dev tun0 metric 600\n"
         "default via 10.0.0.1 dev eth0 metric 100\n", 99),
        ("better than the best", "default dev vpn0 metric 3\n", 2),
        ("metric 1 clamps to 1 rather than 0",
         "default dev vpn0 metric 1\n", 1),
    ]
    for label, output, expected in cases:
        def fake_run(args, **kwargs):
            class Result:
                returncode = 0
                stdout = output
                stderr = ""
            return Result()

        subprocess.run = fake_run  # type: ignore[assignment]
        try:
            got = choose_route_metric()
        except Exception as exc:  # noqa: BLE001
            got = f"raised {type(exc).__name__}"
        subprocess.run = real_run  # type: ignore[assignment]
        check(f"{label}: metric {got}", got == expected, f"wanted {expected}")

    # A metric-0 default route no longer blocks the card.  The card installs
    # the /2 quarters, and the kernel decides by prefix length before it ever
    # compares metrics, so a /2 at any metric beats a metric-0 default and
    # also beats OpenVPN's def1 /1 pair.  Measured in a namespace: the four
    # quarters at metric 50 won every probe with a def1 pair at metric 0
    # present, and still won once WireGuard's policy rules were added.
    # Refusing here used to make the app unusable on every machine with
    # WireGuard running, which is the common case.
    for label, output in (
        ("wireguard's metric-0 route", "default dev wg0 scope link\n"),
        ("a hand-written route with no metric",
         "default via 192.168.1.1 dev wlan0\n"),
    ):
        def zero_run(args, **kwargs):
            class Result:
                returncode = 0
                stdout = output
                stderr = ""
            return Result()

        subprocess.run = zero_run  # type: ignore[assignment]
        try:
            got = choose_route_metric()
        except Exception as exc:  # noqa: BLE001
            check(f"{label} does not block connecting", False, str(exc))
        else:
            check(f"{label}: a usable metric is still returned ({got})",
                  isinstance(got, int) and got >= 1, str(got))
        subprocess.run = real_run  # type: ignore[assignment]

    def failing_run(args, **kwargs):
        class Result:
            returncode = 1
            stdout = ""
            stderr = "no ip"
        return Result()

    subprocess.run = failing_run  # type: ignore[assignment]
    got = choose_route_metric()
    subprocess.run = real_run  # type: ignore[assignment]
    check("an unreadable table falls back to the default metric", got == 5, str(got))


def main() -> int:
    test_available()
    test_create_is_inert()
    test_routing_after_tunnel()
    test_delete()
    test_failures_clean_up()
    test_existing_connection_check()
    test_name_collision()
    test_netmask()
    test_route_metric()
    print(f"\n{PASSED} passed, {FAILED} failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
