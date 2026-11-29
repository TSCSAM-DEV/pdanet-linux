#!/usr/bin/env python3
"""Render the main window in a given state for visual checking.

Usage: render_window.py OUT.png [WIDTH] [HEIGHT] [STATE]
STATE is one of: idle, connecting, connected, error
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gsk", "4.0")
from gi.repository import Adw, Gdk, GLib, Gsk, Gtk

from pdanet_linux.core.adb import Device
from pdanet_linux.core.manager import ConnectionManager, State, Status
from pdanet_linux.core.tun import TunInfo
from pdanet_linux.core.tunnel import TunnelInfo
from pdanet_linux.ui.window import MainWindow

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/pdanet-window.png"
WIDTH = int(sys.argv[2]) if len(sys.argv) > 2 else 460
HEIGHT = int(sys.argv[3]) if len(sys.argv) > 3 else 640
WANT = sys.argv[4] if len(sys.argv) > 4 else "idle"


def log(msg):
    print(msg, flush=True)


def make_status(state: str) -> Status:
    if state == "connected":
        info = TunnelInfo(
            serial="FAKE123",
            device_name="Pixel 7",
            host_port=4711,
            relay_host="127.0.0.1",
            relay_port=4712,
            link="usb",
            established_at=__import__("time").time() - 754,
        )
        return Status(
            state=State.CONNECTED,
            message="Connected to Pixel 7",
            device=Device(serial="FAKE123", state="device", model="Pixel_7"),
            info=info,
            nic=TunInfo(
                interface="pdtun0",
                address="192.0.2.1",
                netmask="255.255.255.0",
                mtu=1500,
                relay_host="127.0.0.1",
                relay_port=4712,
            ),
            bytes_up=1_284_331,
            bytes_down=9_442_118,
            connections=42,
        )
    if state == "connecting":
        return Status(state=State.CONNECTING, message="Connecting over USB…")
    if state == "noroute":
        # Connected, link healthy, but the card is not the default route.
        info = TunnelInfo(
            serial="FAKE123",
            device_name="Pixel 7",
            host_port=4711,
            relay_host="127.0.0.1",
            relay_port=4712,
            link="usb",
            established_at=__import__("time").time() - 120,
        )
        from pdanet_linux.core.manager import ROUTE_WARNING
        return Status(
            state=State.CONNECTED,
            message="The network card is not the default route",
            error=ROUTE_WARNING,
            device=Device(serial="FAKE123", state="device", model="Pixel_7"),
            info=info,
            nic=TunInfo(
                interface="pdtun0",
                address="192.0.2.1",
                netmask="255.255.255.0",
                mtu=1500,
                relay_host="127.0.0.1",
                relay_port=4712,
            ),
            bytes_up=12_331,
            bytes_down=44_118,
            connections=2,
        )
    if state == "checking":
        return Status(state=State.CHECKING, message="Checking the phone…")
    if state == "notether":
        # A phone adb can see, but which is not sharing its connection.
        from pdanet_linux.core.gate import Readiness, Trigger
        return Status(
            state=State.ERROR,
            message="the phone is connected but not tethering",
            error=(
                "Turn on USB tethering in the PdaNet+ app, or join its hotspot. "
                "(the PdaNet server is not listening; sys.usb.config=none)"
            ),
            device=Device(serial="FAKE123", state="device", model="Pixel_7"),
            readiness=Readiness(
                reason="the phone is connected but not tethering",
                detail="the PdaNet server is not listening",
                serial="FAKE123",
            ),
            trigger=Trigger.NONE,
        )
    if state == "error":
        return Status(
            state=State.ERROR,
            message="The phone's PdaNet service did not answer.",
            error=(
                "The phone's PdaNet service did not answer. Open the PdaNet+ app "
                "on the phone and make sure it is in USB tethering mode."
            ),
        )
    return Status()


def main():
    Adw.init()
    app = Adw.Application(application_id="io.github.pdanet_linux.render")
    holder = {}

    def on_activate(application):
        manager = ConnectionManager()
        window = MainWindow(application=application, manager=manager)
        window.set_default_size(WIDTH, HEIGHT)
        window.present()
        holder.update(window=window, manager=manager)
        # The window queues its initial status through GLib.idle_add, so the
        # forced state has to be applied after those callbacks have drained.
        GLib.timeout_add(400, apply_state)
        GLib.timeout_add(1400, capture, application)

    def apply_state():
        window = holder["window"]
        if WANT in ("connected", "notether"):
            window._devices = [Device(serial="FAKE123", state="device", model="Pixel_7")]
            # Pretend the phone already has PdaNet+, as it would in real use.
            window.manager.adb.is_pdanet_installed = lambda serial: True
            window._apply_devices(window._devices)
        window._apply_status(make_status(WANT))
        return False

    def capture(application):
        window = holder["window"]
        width, height = window.get_width(), window.get_height()
        if width <= 1 or height <= 1:
            width, height = WIDTH, HEIGHT

        paintable = Gtk.WidgetPaintable.new(window)
        snapshot = Gtk.Snapshot()
        paintable.snapshot(snapshot, width, height)
        node = snapshot.to_node()
        if node is None:
            log("no node")
            application.quit()
            return False

        renderer = Gsk.CairoRenderer.new()
        renderer.realize(None)
        texture = renderer.render_texture(node, None)
        texture.save_to_png(OUT)
        log(f"wrote {OUT} {texture.get_width()}x{texture.get_height()} state={WANT}")
        renderer.unrealize()

        holder["manager"].shutdown()
        application.quit()
        return False

    app.connect("activate", on_activate)
    app.run([])


if __name__ == "__main__":
    main()
