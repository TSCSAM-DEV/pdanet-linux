#!/usr/bin/env python3
"""Test ConnectionManager: gate, link, relay, and teardown.

Covers the parts that are easy to get wrong and expensive to debug on a real
phone:

* the activation gate refuses when the phone is only charging,
* the gate accepts USB tethering and the hotspot,
* ``connect()`` drives the state machine to CONNECTED and back,
* every failure path tears down what was already created.

The TUN layer is stubbed: creating an interface needs ``CAP_NET_ADMIN``, and
``tools/test_full_chain.py`` already covers it under ``unshare -Urn``.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from pdanet_linux.core.adb import Adb  # noqa: E402
from pdanet_linux.core.gate import ActivationGate, Trigger  # noqa: E402
from pdanet_linux.core.manager import ConnectionManager, State  # noqa: E402
from pdanet_linux.core.socks import Socks5Client  # noqa: E402
from pdanet_linux.core.tun import TunInfo  # noqa: E402

import test_e2e  # noqa: E402  (reuse the fake adb script)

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


class FakeNic:
    """Stands in for VirtualInterface; records what was asked of it."""

    started = 0
    stopped = 0
    routing = 0
    owns_route = True
    #: Whether the card is still in the kernel.  The monitor checks this so a
    #: card that vanished cannot keep being reported as Connected; the double
    #: has to answer it or the monitor crashes on an AttributeError.
    interface_present = True
    #: The sentence the real ``route_conflict`` builds, trimmed to one device.
    #: The monitor shows exactly this text, so the test compares against it.
    conflict_text = (
        "Traffic is not going through the network card: the kernel sends it to "
        "vpn9. The card's /1 routes are not in place, or something more "
        "specific is taking the traffic. Disconnect the other tunnel and "
        "connect again."
    )

    def __init__(self, binary, config, routes=None) -> None:
        self.binary = binary
        self.config = config
        self.routes = routes

    @property
    def is_running(self) -> bool:
        return True

    def start(self) -> TunInfo:
        FakeNic.started += 1
        return TunInfo(
            interface=self.config.interface,
            address=self.config.address,
            netmask=self.config.netmask,
            mtu=self.config.mtu,
            relay_host=self.config.relay_host,
            relay_port=self.config.relay_port,
        )

    def activate_routing(self) -> None:
        FakeNic.routing += 1

    def stop(self) -> None:
        FakeNic.stopped += 1

    def counters(self):
        return (1234, 5678)

    def interface_exists(self) -> bool:
        return FakeNic.interface_present

    def owns_default_route(self) -> bool:
        return FakeNic.owns_route

    def route_conflict(self) -> str | None:
        return None if FakeNic.owns_route else FakeNic.conflict_text


def patch_manager(manager: ConnectionManager) -> None:
    """Replace the TUN layer and the binary lookup with test doubles."""
    import pdanet_linux.core.manager as manager_module

    manager_module.create_interface = lambda binary, config, routes=None: FakeNic(
        binary, config, routes
    )
    manager_module.find_binary = lambda dirs: Path("/bin/true")


def wait_for(manager: ConnectionManager, state: State, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if manager.status.state is state:
            return True
        time.sleep(0.05)
    return manager.status.state is state


def build_env() -> tuple[Adb, Path]:
    tmp = scratch_dir()
    fake_adb = tmp / "adb"
    fake_adb.write_text(test_e2e.FAKE_ADB)
    fake_adb.chmod(0o755)
    state = tmp / "forwards.txt"
    if state.exists():
        state.unlink()
    os.environ["FAKE_ADB_STATE"] = str(state)
    # Every relay the fake adb spawns watches this pid and exits with it.
    # Without it each run leaves a listener behind that answers connections
    # for a mock phone that no longer exists, and a later run binds the same
    # port -- so the failure appears in whichever test runs next, not here.
    os.environ["FAKE_ADB_PARENT"] = str(os.getpid())
    return Adb(fake_adb), state


def test_gate() -> None:
    print("\n[activation gate]")
    adb, _state = build_env()
    gate = ActivationGate(adb)

    readiness = gate.check()
    check("gate is ready with USB tethering", readiness.ready,
          readiness.detail)
    check("gate reports USB", readiness.trigger is Trigger.USB_TETHER,
          str(readiness.trigger))

    # The fake adb reports rndis, so a hotspot check must not be consulted.
    ok, detail = gate.usb_tethering_active("FAKE123456")
    check("usb_tethering_active true", ok, detail)

    # A phone that is plugged in but not tethering must be refused.  The fake
    # adb answers 'sys.usb.config' with 'rndis,adb' for every getprop, so build
    # a variant that reports a charging-only configuration instead.
    tmp = scratch_dir()
    idle_adb = tmp / "adb-idle"
    idle_source = (
        test_e2e.FAKE_ADB
        .replace('out("rndis,adb\\n")', 'out("mtp,adb\\n")')
        .replace(
            'out("TETHERING_USB state CONNECTED\\n")',
            'out("TETHERING_USB state DISCONNECTED\\n")',
        )
        .replace(
            'out("3: rndis0: <UP> mtu 1500\\n    inet 192.168.42.129/24 '
            'brd 192.168.42.255\\n")',
            'out("")\n',
        )
    )
    idle_adb.write_text(idle_source)
    idle_adb.chmod(0o755)
    idle_gate = ActivationGate(Adb(idle_adb))
    idle_ok, idle_detail = idle_gate.usb_tethering_active("FAKE123456")
    check("idle phone is not tethering", not idle_ok, idle_detail)

    verdict = idle_gate.check()
    check("gate refuses an idle phone", not verdict.ready, verdict.reason)
    check("gate explains itself", bool(verdict.detail), verdict.detail)


def test_manager_connect() -> None:
    print("\n[manager connect/disconnect]")
    adb, _state = build_env()

    phone_port = 18742
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"MANAGER-OK"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    http_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    import mock_phone

    mock_phone.serve(
        port=phone_port,
        verbose=False,
        routes={("93.184.216.34", 80): ("127.0.0.1", http_port)},
    )
    time.sleep(0.2)
    os.environ["FAKE_PHONE_PORT"] = str(phone_port)

    manager = ConnectionManager(adb)
    patch_manager(manager)

    seen: list[State] = []
    manager.add_listener(lambda status: seen.append(status.state))

    manager.connect_async()
    check("reaches CONNECTED", wait_for(manager, State.CONNECTED),
          str(manager.status.state))

    status = manager.status
    check("nic info present", status.nic is not None)
    check("trigger recorded", status.trigger is Trigger.USB_TETHER,
          str(status.trigger))
    check("gate verdict present", status.readiness is not None and status.readiness.ready)

    info = status.info
    assert info is not None
    client = Socks5Client(info.relay_host, info.relay_port, timeout=10)
    sock = client.connect("93.184.216.34", 80)
    sock.sendall(b"GET / HTTP/1.0\r\nHost: x\r\n\r\n")
    received = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        received += chunk
    sock.close()
    check("traffic flows", b"MANAGER-OK" in received,
          received[:60].decode("latin-1"))
    check("routing was activated", FakeNic.routing >= 1, str(FakeNic.routing))

    time.sleep(0.3)
    manager.disconnect_async()
    check("returns to DISCONNECTED",
          wait_for(manager, State.DISCONNECTED), str(manager.status.state))
    check("nic was stopped", FakeNic.stopped >= 1, str(FakeNic.stopped))
    check("state sequence is sane",
          seen.index(State.CONNECTED) < seen.index(State.DISCONNECTED),
          str(seen))

    manager.shutdown()
    httpd.shutdown()


def test_manager_refuses() -> None:
    print("\n[manager refuses an idle phone]")
    tmp = scratch_dir()
    idle_adb = tmp / "adb-idle"
    if not idle_adb.exists():
        print("  SKIP  (no idle adb from the gate test)")
        return
    os.environ["FAKE_PHONE_PORT"] = "1"
    manager = ConnectionManager(Adb(idle_adb))
    patch_manager(manager)

    manager.connect_async()
    check("ends in ERROR", wait_for(manager, State.ERROR), str(manager.status.state))
    status = manager.status
    check("error mentions tethering", "tether" in (status.error or "").lower(),
          (status.error or "")[:80])
    check("no nic was created", FakeNic.started == 0 or status.nic is None)
    manager.shutdown()


def test_manager_reports_metric_failure() -> None:
    print("\n[a failure while choosing the route metric is reported]")
    adb, _state = build_env()

    import pdanet_linux.core.manager as manager_module
    from pdanet_linux.core.tun import TunError

    real_choose = manager_module.choose_route_metric
    started_before = FakeNic.started

    # The metric is negotiated before any work is done, so a refusal there must
    # end the attempt cleanly rather than half-opening the phone link.  It no
    # longer refuses metric 0 (the /1 routes make that unnecessary), but the
    # error path still has to be correct for any other TunError.
    def refuses() -> int:
        raise TunError("the routing table could not be read")

    manager = ConnectionManager(adb)
    patch_manager(manager)
    manager_module.choose_route_metric = refuses  # type: ignore[assignment]
    try:
        manager.connect_async()
        check("ends in ERROR", wait_for(manager, State.ERROR),
              str(manager.status.state))
        status = manager.status
        check("the reason is shown to the user",
              "routing table" in (status.error or ""), (status.error or "")[:80])
        check("no network card was created",
              FakeNic.started == started_before,
              f"{FakeNic.started - started_before} created")
    finally:
        manager_module.choose_route_metric = real_choose  # type: ignore
        manager.shutdown()


def test_monitor_notices_a_card_that_carries_nothing() -> None:
    print("\n[the monitor notices when the card is not the default route]")
    adb, _state = build_env()
    os.environ["FAKE_PHONE_PORT"] = "1"

    import pdanet_linux.core.manager as manager_module
    from pdanet_linux.core.adb import Device
    from pdanet_linux.core.tunnel import TunnelInfo

    manager = ConnectionManager(adb)
    patch_manager(manager)

    # Pretend the connect already succeeded: a live tunnel and a card, so only
    # the monitor's routing check is under test.
    real_start = manager.tunnel.start

    def fake_start(device=None):
        return TunnelInfo(
            serial="FAKE123", device_name="Pixel", host_port=1,
            relay_host="127.0.0.1", relay_port=1, link="usb",
            established_at=time.time(),
        )

    manager.tunnel.start = fake_start  # type: ignore[assignment]
    manager._nic = FakeNic(Path("/bin/true"), manager_module.TunConfig())
    manager._status.state = State.CONNECTED
    manager._status.info = fake_start()

    FakeNic.owns_route = False
    manager.tunnel.health_check = lambda: True  # type: ignore[assignment]
    manager._stop_monitor.clear()
    manager._start_monitor()
    try:
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if manager.status.error == FakeNic.conflict_text:
                break
            time.sleep(0.1)
        check("the monitor reports that traffic is not going through the card",
              manager.status.error == FakeNic.conflict_text,
              (manager.status.error or "")[:80])
        check("the message names the device that is winning",
              "vpn9" in (manager.status.error or ""),
              (manager.status.error or "")[:80])
        check("the heading does not claim the card is carrying traffic",
              manager.status.message != "Connected",
              manager.status.message)

        # Now let the route be ours again and confirm the warning clears
        # instead of sticking forever.
        FakeNic.owns_route = True
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if manager.status.error is None:
                break
            time.sleep(0.1)
        check("the warning clears when the card owns the route again",
              manager.status.error is None, (manager.status.error or "")[:80])
    finally:
        FakeNic.owns_route = True
        manager._stop_monitor.set()
        manager.tunnel.start = real_start  # type: ignore[assignment]
        manager._nic = None
        manager.shutdown()


def test_monitor_notices_a_vanished_card() -> None:
    print("\n[the monitor notices when the card disappeared]")
    adb, _state = build_env()
    os.environ["FAKE_PHONE_PORT"] = "1"

    import pdanet_linux.core.manager as manager_module
    from pdanet_linux.core.tunnel import TunnelInfo

    manager = ConnectionManager(adb)
    patch_manager(manager)

    def fake_start(device=None):
        return TunnelInfo(
            serial="FAKE123", device_name="Pixel", host_port=1,
            relay_host="127.0.0.1", relay_port=1, link="usb",
            established_at=time.time(),
        )

    manager.tunnel.start = fake_start  # type: ignore[assignment]
    manager._nic = FakeNic(Path("/bin/true"), manager_module.TunConfig())
    manager._status.state = State.CONNECTED
    manager._status.info = fake_start()

    # The link still answers -- that is exactly the trap.  The phone link probe
    # is happy and the tunnel process is alive; only the card is gone, which
    # is what NetworkManager being restarted looks like.  The monitor must not
    # keep reporting Connected.
    FakeNic.owns_route = True
    FakeNic.interface_present = False
    manager.tunnel.health_check = lambda: True  # type: ignore[assignment]
    manager._stop_monitor.clear()
    manager._start_monitor()
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if manager.status.state is State.ERROR:
                break
            time.sleep(0.1)
        check("the vanished card drops the app out of Connected",
              manager.status.state is State.ERROR,
              str(manager.status.state))
        check("the error names the card, not the cable",
              "network card" in (manager.status.error or ""),
              (manager.status.error or "")[:90])
        check("the card is cleared from the status",
              manager.status.nic is None, str(manager.status.nic))
    finally:
        FakeNic.interface_present = True
        manager._stop_monitor.set()
        manager._nic = None
        manager.shutdown()


def test_auto_connect() -> None:
    print("\n[auto-connect watcher]")
    adb, _state = build_env()

    phone_port = 18743
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"AUTO-OK"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    http_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    import mock_phone

    mock_phone.serve(
        port=phone_port,
        verbose=False,
        routes={("93.184.216.34", 80): ("127.0.0.1", http_port)},
    )
    time.sleep(0.2)
    os.environ["FAKE_PHONE_PORT"] = str(phone_port)

    # Nobody calls connect(): the watcher must notice the phone is tethering
    # and start the tunnel by itself.
    manager = ConnectionManager(adb, auto_connect=True)
    patch_manager(manager)
    check("auto-connects without a click", wait_for(manager, State.CONNECTED, 30.0),
          str(manager.status.state))
    check("auto trigger is USB", manager.status.trigger is Trigger.USB_TETHER,
          str(manager.status.trigger))

    # A manual disconnect has to stick: the watcher must not immediately
    # reconnect to the same trigger.
    manager.disconnect_async()
    check("disconnects on request", wait_for(manager, State.DISCONNECTED),
          str(manager.status.state))
    time.sleep(6.0)
    check("stays disconnected after a manual disconnect",
          manager.status.state is State.DISCONNECTED, str(manager.status.state))

    manager.shutdown()
    httpd.shutdown()


def test_gate_xiaomi() -> None:
    """A ROM that hides the tethering state must still be recognised.

    Xiaomi/MIUI (and others) keep ``sys.usb.config`` at ``none``, never
    publish ``TETHERING_USB`` and create no ``rndis0``, even while the PdaNet
    app is in USB mode and listening.  The listening socket is the only
    reliable signal there, so the gate has to consult it.
    """
    print("\n[gate on a ROM that hides tethering state]")
    tmp = scratch_dir()
    hidden = tmp / "adb-hidden"
    source = (
        test_e2e.FAKE_ADB
        # The ROM reports nothing useful about USB.
        .replace('out("rndis,adb\\n")', 'out("none\\n")')
        .replace('out("TETHERING_USB state CONNECTED\\n")', 'out("")\n')
        .replace(
            'out("3: rndis0: <UP> mtu 1500\\n    inet 192.168.42.129/24 '
            'brd 192.168.42.255\\n")',
            'out("")\n',
        )
        # But the PdaNet server is listening on 8739 (0x2223), as it does
        # whenever the app is in USB mode.
        .replace(
            '    elif "cat /proc/net/unix" in shell_cmd:',
            '    elif "cat /proc/net/tcp" in shell_cmd:\n'
            '        out("  sl  local_address rem_address   st\\n"\n'
            '            "   0: 00000000000000000000000000000000:2223 '
            '00000000000000000000000000000000:0000 0A 0:0 0:0 0 10334\\n")\n'
            '    elif "cat /proc/net/unix" in shell_cmd:',
        )
    )
    hidden.write_text(source)
    hidden.chmod(0o755)

    gate = ActivationGate(Adb(hidden))
    ok, detail = gate.pdanet_server_listening("FAKE123456")
    check("listening socket is detected", ok, detail)
    check("detail names the port", "8739" in detail, detail)

    ok, detail = gate.usb_tethering_active("FAKE123456")
    check("gate accepts the hidden-state phone", ok, detail)

    verdict = gate.check()
    check("verdict is ready", verdict.ready, verdict.detail)
    check("verdict is USB", verdict.trigger is Trigger.USB_TETHER,
          str(verdict.trigger))


def test_gate_no_server() -> None:
    """With no listening socket and no other signal, the gate must refuse."""
    print("\n[gate refuses when nothing indicates sharing]")
    tmp = scratch_dir()
    idle = tmp / "adb-noserver"
    source = (
        test_e2e.FAKE_ADB
        .replace('out("rndis,adb\\n")', 'out("none\\n")')
        .replace('out("TETHERING_USB state CONNECTED\\n")', 'out("")\n')
        .replace(
            'out("3: rndis0: <UP> mtu 1500\\n    inet 192.168.42.129/24 '
            'brd 192.168.42.255\\n")',
            'out("")\n',
        )
        .replace(
            '    elif "cat /proc/net/unix" in shell_cmd:',
            '    elif "cat /proc/net/tcp" in shell_cmd:\n'
            '        out("  sl  local_address rem_address   st\\n"\n'
            '            "   0: 0100007F:0035 00000000:0000 0A 0:0 0:0 0 1052\\n")\n'
            '    elif "cat /proc/net/unix" in shell_cmd:',
        )
    )
    idle.write_text(source)
    idle.chmod(0o755)

    gate = ActivationGate(Adb(idle))
    ok, detail = gate.pdanet_server_listening("FAKE123456")
    check("no listening socket is reported", not ok, detail)
    verdict = gate.check()
    check("gate refuses", not verdict.ready, verdict.detail)


#: Where this run writes its fake adb scripts.  It used to be a fixed name
#: under /tmp, which stayed behind after every run and which any other
#: process could have created first.  Now it is a private directory that
#: main() removes however the run ends.
_SCRATCH: Path | None = None


def scratch_dir() -> Path:
    if _SCRATCH is None:
        raise RuntimeError("scratch directory not created; call main() first")
    return _SCRATCH


def main() -> int:
    global _SCRATCH
    with tempfile.TemporaryDirectory(prefix="pdanet-manager-") as scratch:
        _SCRATCH = Path(scratch)
        return run_all()


def run_all() -> int:
    for test in (test_gate, test_gate_xiaomi, test_gate_no_server,
                 test_manager_connect, test_manager_refuses,
                 test_manager_reports_metric_failure,
                 test_monitor_notices_a_card_that_carries_nothing,
                 test_monitor_notices_a_vanished_card,
                 test_auto_connect):
        try:
            test()
        except Exception:
            global FAILED
            FAILED += 1
            print(f"  ERROR in {test.__name__}:")
            traceback.print_exc()
    print(f"\n{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
