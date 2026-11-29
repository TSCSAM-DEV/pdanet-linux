#!/usr/bin/env python3
"""Run the real application against a fake tray host and report what it did.

This is the body of ``test_tray_exit.py``'s live half.  It is a separate
script because it has to be started by ``dbus-run-session`` with a config that
knows no activatable service, so that nothing on the desktop is ever brought
up by a test.  Start it through the test, not by hand.

The argument is the case to run:

    with-host   a fake host owns the tray watcher name on the private bus,
                which is what a desktop with a tray looks like to the program
    no-host     nothing owns it, which is what a desktop without a tray looks
                like: there the close button must end the program
    tray-exit   the with-host case again, but the program is ended from the
                tray while the window is hidden, which is the one state a
                hidden window could keep a program alive in

The connection manager is replaced by a stub, so no device is scanned, no
NetworkManager connection is touched and no route is changed.

The tray lives in a helper process that takes a bus name derived from the
application id.  That is harmless here only because the private bus is this
run's alone: on the real session the name belongs to the user's own running
copy, which is why this script must never be started outside
``dbus-run-session``.

Exit ends the program, so it is exercised last and its effect is reported
after ``run()`` has returned.
"""

from __future__ import annotations

import sys

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gio, GLib, Gtk  # noqa: E402

ROOT = sys.argv[2] if len(sys.argv) > 2 else None
CASE = sys.argv[1] if len(sys.argv) > 1 else ""
CASES = ("with-host", "no-host", "tray-exit")
if not ROOT or CASE not in CASES:
    raise SystemExit("usage: tray_case.py with-host|no-host|tray-exit PROJECT_ROOT")
WITH_HOST = CASE in ("with-host", "tray-exit")
FROM_TRAY = CASE == "tray-exit"
sys.path.insert(0, ROOT)

from pdanet_linux import __app_id__, app as app_module  # noqa: E402
from pdanet_linux.core.manager import State  # noqa: E402
from pdanet_linux.ui.tray_protocol import (  # noqa: E402
    INTERFACE, MENU_ITEMS, OBJECT_PATH, WATCHER,
)

VERDICT = {"ok": True}
HOST = {"items": [], "owned": False}


def say(text: str) -> None:
    print(f"  {text}", flush=True)


def expect(name: str, got, want) -> None:
    good = got == want
    VERDICT["ok"] = VERDICT["ok"] and good
    say(f"{'PASS' if good else 'FAIL'}  {name}: got {got!r}"
        + ("" if good else f", want {want!r}"))


class StubStatus:
    state = State.DISCONNECTED
    message = "stub"
    error = None
    info = None
    nic = None
    readiness = None


class StubManager:
    """Enough of a ConnectionManager for the window, doing nothing real."""

    def __init__(self) -> None:
        self.status = StubStatus()
        self.adb = None
        self.shut_down = False

    def add_listener(self, listener) -> None:
        pass

    def remove_listener(self, listener) -> None:
        pass

    def scan_devices_async(self, done) -> None:
        GLib.idle_add(lambda: done([]))

    def connect_async(self, *args, **kwargs) -> None:
        pass

    def disconnect_async(self) -> None:
        pass

    def shutdown(self) -> None:
        self.shut_down = True


def host_call(conn, sender, path, iface, method, params, invocation) -> None:
    if method == "RegisterStatusNotifierItem":
        HOST["items"].append(params.unpack()[0])
    invocation.return_value(None)


if WITH_HOST:
    _bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    _xml = ('<node><interface name="org.kde.StatusNotifierWatcher">'
            '<method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>'
            '<method name="RegisterStatusNotifierHost"/>'
            '<property type="b" name="IsStatusNotifierHostRegistered" access="read"/>'
            '<property type="as" name="RegisteredStatusNotifierItems" access="read"/>'
            '<property type="i" name="ProtocolVersion" access="read"/>'
            '</interface></node>')
    _info = Gio.DBusNodeInfo.new_for_xml(_xml)
    _bus.register_object("/StatusNotifierWatcher", _info.interfaces[0], host_call)
    Gio.bus_own_name(
        Gio.BusType.SESSION, WATCHER, Gio.BusNameOwnerFlags.NONE,
        None, lambda c, n: HOST.__setitem__("owned", True), None,
    )


def helper_interface() -> str:
    """The helper's own description of what it exposes, read from the bus."""
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return bus.call_sync(
        __app_id__ + ".Tray", OBJECT_PATH,
        "org.freedesktop.DBus.Introspectable", "Introspect", None,
        None, Gio.DBusCallFlags.NONE, 2000, None,
    ).unpack()[0]


def in_app_labels(window) -> list[str]:
    labels = []
    box = window.menu_button.get_popover().get_child()
    child = box.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.Button):
            labels.append(child.get_label())
        child = child.get_next_sibling()
    return labels


def start() -> bool:
    say(f"case = {CASE}")
    # The helper is a separate process; it needs a moment to start and report.
    GLib.timeout_add(2600, lambda: check_menus(application))
    return False


def check_menus(app) -> bool:
    window = app.window
    tray = app.tray
    expect("the helper process is running", tray.built, True)
    expect("a tray host is on the bus", HOST["owned"], WITH_HOST)
    expect("the helper reports an icon", tray.available, WITH_HOST)
    expect("the window's menu", in_app_labels(window),
           ["About PdaNet for Linux", "Exit"])
    if WITH_HOST:
        expect("one icon reached the tray host", len(HOST["items"]), 1)

    xml = helper_interface()
    expect("the helper exposes its interface", f'<interface name="{INTERFACE}">' in xml, True)
    expect("the tray menu the program asks for",
           [label for label, _ in MENU_ITEMS], ["Open PdaNet", "Exit"])
    expect("no Connect / Disconnect item in the tray menu",
           any("Connect" in label for label, _ in MENU_ITEMS), False)

    # The close button.  What it did is checked once the main loop has run.
    window.close()
    GLib.timeout_add(900, lambda: check_close(app))
    return False


def check_close(app) -> bool:
    window = app.window
    tray = app.tray
    if tray.available:
        expect("the close button leaves the program running", app._quitting, False)
        expect("the close button hides the window", window.get_visible(), False)
        if FROM_TRAY:
            # Ended from the tray while the window is hidden, the way a user
            # who closed the window and then changed their mind would do it.
            expect("the window is hidden when Exit is chosen", window.get_visible(), False)
            action = app.lookup_action("tray-quit")
            expect("the tray's Exit action exists", action is not None, True)
            action.activate(None)
            return False
        # What the tray's "Open PdaNet" item does.
        app._show_window()
        GLib.timeout_add(500, lambda: check_reopen_then_exit(app))
        return False
    # With no tray there is nothing to hide behind, so the close button lets
    # the window go and the program ends by itself.
    say("  no tray: the window closed; the program should now end")
    return False


def check_reopen_then_exit(app) -> bool:
    window = app.window
    expect("the tray's 'Open PdaNet' brings the window back", window.get_visible(), True)

    # The window's own Exit item, last because it ends the program.
    window._on_exit_clicked(window.menu_button)
    return False


application = app_module.PdaNetApplication()
application.manager = StubManager()
application.connect("activate", lambda _a: GLib.idle_add(start))
GLib.timeout_add_seconds(30, lambda: (say("TIMEOUT"), application.quit()) or False)

shutdown_seen = []
application.connect("shutdown", lambda _a: shutdown_seen.append(True))

rc = application.run([])

expect("the program ended", rc, 0)
expect("shutdown ran", bool(shutdown_seen), True)
expect("the manager was shut down", application.manager.shut_down, True)
tray = application.tray
if tray is not None:
    expect("the helper was ended with the program", tray.built, False)
if WITH_HOST:
    what = "the tray's Exit" if FROM_TRAY else "the window's Exit"
    expect(f"{what} marked the program as quitting", application._quitting, True)
say("RESULT: " + ("ALL PASS" if VERDICT["ok"] else "FAILURES ABOVE"))
sys.exit(0 if VERDICT["ok"] else 1)
