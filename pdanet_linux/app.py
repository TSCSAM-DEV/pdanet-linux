"""Application entry point."""

from __future__ import annotations

import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from . import __app_id__, __app_name__, __version__  # noqa: E402
from .core.manager import ConnectionManager, State  # noqa: E402
from .core.tun import default_asset_dirs, find_binary  # noqa: E402
from .ui.tray import TrayIcon  # noqa: E402
from .ui.window import MainWindow  # noqa: E402


class PdaNetApplication(Adw.Application):
    """The GTK application object."""

    def __init__(self) -> None:
        super().__init__(
            application_id=__app_id__,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        # A report of this run's connection decisions, for when something goes
        # wrong on a desktop the program cannot be watched on.  Opened before
        # the manager so that nothing it does goes unrecorded.
        from .core import report

        # Only when asked for: see report.py.  Off, nothing is written and
        # nothing is opened.
        if report.enabled():
            report.start(f"version {__version__}")
            report.log("start", program=f"pid={os.getpid()}", python=sys.version.split()[0],
                       tunnel_binary=str(find_binary()))
        # sweep_orphans: at start-up, in the background, close any tunnel an
        # earlier run left behind.  Only the application turns it on; tests
        # and renderers that build a manager never reach outside themselves.
        self.manager = ConnectionManager(auto_connect=True, sweep_orphans=True)
        self.window: MainWindow | None = None
        self.tray: TrayIcon | None = None
        self._quitting = False

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", self._on_quit)
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<primary>q"])

        connect_action = Gio.SimpleAction.new("connect", None)
        connect_action.connect("activate", self._on_connect_action)
        self.add_action(connect_action)
        self.set_accels_for_action("app.connect", ["<primary>Return"])

        self.manager.add_listener(self._on_status_for_tray)

    def do_activate(self) -> None:  # noqa: N802 - GTK naming
        if self.window is None:
            self.window = MainWindow(application=self, manager=self.manager)
            self.window.connect("close-request", self._on_close_request)
        self.window.present()
        if self.tray is None:
            self._init_tray()

    def do_shutdown(self) -> None:  # noqa: N802 - GTK naming
        if self.window is not None:
            self.window.close_requested()
        if self.tray is not None:
            self.tray.destroy()
        self.manager.shutdown()
        from .core import report

        if report.enabled():
            report.log("end", how="shutdown")
            report.stop()
        Adw.Application.do_shutdown(self)

    def _init_tray(self) -> None:
        self.tray = TrayIcon(
            app_id=__app_id__,
            on_show=self._show_window,
            on_quit=self._on_quit,
        )
        # Register the menu actions even when there is no tray, so the two
        # things the tray menu does can always be invoked by name.
        self.tray.attach_actions(self)
        # A window hidden behind the icon has to come back if the icon goes:
        # with neither a window nor an icon there would be no way back in.
        self.tray.on_presence_changed = self._on_tray_presence_changed
        # The icon is told the current state once here.  Later changes arrive
        # through the listener below, so there is no need to ask the tray
        # whether it is ready: it keeps the state if it is not.
        self._set_tray_status(
            self.manager.status.state is State.CONNECTED,
            self.manager.status.message or __app_name__,
        )

    def _on_status_for_tray(self, status) -> None:
        if self.tray is not None:
            connected = status.state is State.CONNECTED
            message = status.message or __app_name__
            # Listeners fire on worker threads; touching the indicator from
            # there is not safe, so hop to the main loop first.
            GLib.idle_add(self._set_tray_status, connected, message)

    def _show_window(self) -> None:
        if self.window is None:
            self.window = MainWindow(application=self, manager=self.manager)
            self.window.connect("close-request", self._on_close_request)
        self.window.set_visible(True)
        self.window.present()

    def _set_tray_status(self, connected: bool, message: str) -> bool:
        if self.tray is not None:
            self.tray.set_status(connected, message)
        return False

    def _on_close_request(self, *_args) -> bool:
        """The close button hides the window when a tray icon is there to
        bring it back, and lets the window close when there is not.

        A program that hides its only window behind an icon nobody can see
        cannot be reopened or stopped, so the tray is asked each time rather
        than decided once at start-up: a host can appear or go away while the
        program runs.
        """
        if self._quitting or self.tray is None or not self.tray.available:
            return False
        if self.window is not None:
            self.window.set_visible(False)
        return True

    def _on_tray_presence_changed(self) -> bool:
        """Bring the window back if it was hidden and the icon is gone."""
        tray = self.tray
        if (not self._quitting and tray is not None and not tray.available
                and self.window is not None and not self.window.get_visible()):
            self.window.present()
        return False

    def _on_quit(self, *_args) -> None:
        self._quitting = True
        self.manager.shutdown()
        self.quit()

    def _on_connect_action(self, *_args) -> None:
        if self.window is not None:
            self.window._on_connect_clicked(self.window.connect_button)


def main(argv: list[str] | None = None) -> int:
    app = PdaNetApplication()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
