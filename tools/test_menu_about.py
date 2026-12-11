#!/usr/bin/env python3
"""Prove the main menu dismisses itself and the About window can be reopened.

Two things went wrong here, both reported from a real desktop:

1. Choosing **About** left the menu hanging over the window.  The popover is
   built from plain ``Gtk.Button``s, not ``Gtk.ModelButton``s, and GTK only
   dismisses a popover on its own when a menu item activates -- a button's
   ``clicked`` does not.  Only the Exit item popped down, because it did so
   by hand.

2. The About window could be closed once and then never again.  It is built
   once and kept (see ``MainWindow._show_about``), but a plain ``close()``
   *destroys* a window in GTK 4, so the next ``present()`` acted on a dead
   object: GTK printed "A window is shown after it has been destroyed", the
   window did not appear, and the close button of a window that was never
   really shown did nothing.  Measured on GTK 4.14: first close hid it,
   second close left it visible.

Both are exercised here on the real widgets.  Needs a display: run it under
``xvfb-run``.  It never touches adb, the network, or the user's session.

    xvfb-run -a python3 -I tools/test_menu_about.py
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk  # noqa: E402

from pdanet_linux.core.manager import Status  # noqa: E402
from pdanet_linux.ui.window import MainWindow  # noqa: E402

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


class StubManager:
    """The window's manager dependency, with nothing outside this process.

    No adb, no tunnel, no NetworkManager: the window only needs ``status``,
    the listener pair, and the two async entry points.
    """

    class _Adb:
        def is_pdanet_installed(self, serial: str) -> bool:
            return True

        def available(self) -> bool:
            return False

    def __init__(self) -> None:
        self.adb = self._Adb()
        self._status = Status()

    @property
    def status(self) -> Status:
        return self._status

    def add_listener(self, callback) -> None:
        pass

    def remove_listener(self, callback) -> None:
        pass

    def scan_devices_async(self, done) -> None:
        done([])

    def connect_async(self, *args, **kwargs) -> None:
        pass

    def disconnect_async(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


def find_about_button(popover: Gtk.Popover) -> Gtk.Button | None:
    child = popover.get_child()
    if child is None:
        return None
    widget = child.get_first_child()
    while widget is not None:
        if isinstance(widget, Gtk.Button):
            label = widget.get_label() or ""
            if "About" in label:
                return widget
        widget = widget.get_next_sibling()
    return None


def main() -> int:
    app = Adw.Application(application_id="io.github.pdanet_linux.menuabouttest")
    state: dict[str, object] = {}

    def on_activate(application) -> None:
        window = MainWindow(manager=StubManager(), application=application)
        window.present()
        popover = window.menu_button.get_popover()

        def open_menu() -> bool:
            window.menu_button.popup()
            GLib.timeout_add(250, click_about)
            return False

        def click_about() -> bool:
            state["popover_open_before"] = popover.get_visible()
            button = find_about_button(popover)
            state["about_button_found"] = button is not None
            if button is not None:
                button.emit("clicked")
            GLib.timeout_add(350, after_click)
            return False

        def after_click() -> bool:
            state["popover_open_after"] = popover.get_visible()
            state["about_visible"] = (window.about_window is not None
                                      and window.about_window.get_visible())
            if window.about_window is not None:
                window.about_window.close()
            GLib.timeout_add(250, after_first_close)
            return False

        def after_first_close() -> bool:
            state["visible_after_close_1"] = window.about_window.get_visible()
            window._show_about()
            GLib.timeout_add(250, after_reopen)
            return False

        def after_reopen() -> bool:
            state["visible_after_reopen"] = window.about_window.get_visible()
            window.about_window.close()
            GLib.timeout_add(250, after_second_close)
            return False

        def after_second_close() -> bool:
            state["visible_after_close_2"] = window.about_window.get_visible()
            window._show_about()
            GLib.timeout_add(250, after_second_reopen)
            return False

        def after_second_reopen() -> bool:
            state["visible_after_reopen_2"] = window.about_window.get_visible()
            application.quit()
            return False

        GLib.timeout_add(350, open_menu)

    app.connect("activate", on_activate)
    app.run([])

    print("\n[menu and About]")
    check("the menu was open before the click", state.get("popover_open_before") is True)
    check("the About item was found", state.get("about_button_found") is True)
    check("choosing About dismisses the menu", state.get("popover_open_after") is False,
          f"popover visible = {state.get('popover_open_after')}")
    check("About opened", state.get("about_visible") is True)
    check("its close button hides it", state.get("visible_after_close_1") is False,
          f"visible = {state.get('visible_after_close_1')}")
    check("and it can be opened again", state.get("visible_after_reopen") is True,
          f"visible = {state.get('visible_after_reopen')}")
    check("and closed again", state.get("visible_after_close_2") is False,
          f"visible = {state.get('visible_after_close_2')}")
    check("and opened a third time", state.get("visible_after_reopen_2") is True,
          f"visible = {state.get('visible_after_reopen_2')}")

    print(f"\nMENU/ABOUT: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
