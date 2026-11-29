#!/usr/bin/env python3
"""Check the fallback interface's route commands without touching the system.

``PrivilegedInterface`` is the path used when NetworkManager is missing: it
creates the device with ``ip tuntap`` through ``pkexec``/``sudo`` and installs
routes itself.  Every command is executed through ``_run_privileged``, so
replacing that one function is enough to inspect exactly what it would run --
no device is created and no route is added.

The property worth pinning down is the metric: it must come from the config,
which the manager fills from :func:`choose_route_metric`, not from the module
constant.  A hard-coded metric here would quietly undo the negotiation and
leave the card losing to an existing VPN route on the fallback path.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pdanet_linux.core import tun  # noqa: E402
from pdanet_linux.core.tun import (  # noqa: E402
    PrivilegedInterface,
    TunConfig,
    choose_route_metric,
)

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


class Recorder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args, timeout: float = 30.0):
        self.calls.append(list(args))
        return 0, ""


def main() -> int:
    real = tun._run_privileged

    print("[routes carry the negotiated metric]")
    recorder = Recorder()
    tun._run_privileged = recorder  # type: ignore[assignment]
    try:
        config = TunConfig(route_metric=42, default_route=True, map_dns=True)
        nic = PrivilegedInterface(Path("/bin/true"), config)
        nic.activate_routing()
    finally:
        tun._run_privileged = real  # type: ignore[assignment]

    route_calls = [c for c in recorder.calls if c[:3] == ["ip", "route", "replace"]]
    check("routes were installed", bool(route_calls), str(recorder.calls))
    metrics = set()
    for call in route_calls:
        if "metric" in call:
            metrics.add(call[call.index("metric") + 1])
    check("every route uses the configured metric", metrics == {"42"}, str(metrics))
    check("no route uses the module constant",
          str(tun.ROUTE_METRIC) not in metrics, str(metrics))

    print("\n[the routes that must exist]")
    joined = [" ".join(c) for c in route_calls]
    # The fallback installs the same /2 quarters as the NetworkManager path:
    # a plain default route is hidden by a policy-routing VPN's
    # `suppress_prefixlength 0`, and OpenVPN's def1 /1 pair beats it on
    # metric.  A /2 route is longer than both and is suppressed by neither.
    for route in ("0.0.0.0/2", "64.0.0.0/2", "128.0.0.0/2", "192.0.0.0/2"):
        check(f"the {route} quarter is installed",
              any(f"ip route replace {route}" in j for j in joined), str(joined))
    check("no plain default route is installed",
          not any("ip route replace default" in j for j in joined), str(joined))
    check("the resolver is routed into the card",
          any(f"{config.dns}/32" in j for j in joined), str(joined))
    check("the mapped DNS range is routed into the card",
          any(config.mapped_dns_route in j for j in joined), str(joined))

    print("\n[the metric still wins against a real table shape]")
    import subprocess

    real_run = subprocess.run

    def fake_run(args, **kwargs):
        class Result:
            returncode = 0
            stdout = "default dev wg0 metric 100\n"
            stderr = ""

        return Result()

    subprocess.run = fake_run  # type: ignore[assignment]
    try:
        metric = choose_route_metric()
    finally:
        subprocess.run = real_run  # type: ignore[assignment]
    check("the negotiated metric is lower than the best existing route",
          metric < 100, str(metric))

    print(f"\nFALLBACK ROUTES: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
