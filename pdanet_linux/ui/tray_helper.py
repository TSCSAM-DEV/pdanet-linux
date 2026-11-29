"""The tray icon, in a process of its own.

Why a separate process: the tray library that GNOME's tray host actually
lists is ``AyatanaAppIndicator3``, which is bound to GTK3, and GTK3 cannot be
loaded into a process that has GTK4.  Measured on the desktop this was built
on: an indicator made with the newer, GTK4-friendly
``AyatanaAppIndicatorGlib`` is never listed by the host -- the library reports
itself connected, the host never hears of it -- while one made with
``AyatanaAppIndicator3`` is listed at once.  So ``tray.py`` runs this file as
a child process; it loads GTK3 and that library and owns the icon.

The two processes talk over the session bus on a name derived from the
application id, so nothing else can pose as either of them:

    helper      -> application   ``State`` signal: the icon is on a tray, or
                                    it is not (no tray host)
    application -> helper        ``SetStatus``: connected or not, and the text
                                    for the icon
    helper      -> application   ``Activate`` signal: the user chose Open or
                                    Exit in the tray menu
    application -> helper        ``Quit``: the application is ending

    application -> helper        ``ReportState``: asks for the State signal to
                                    be sent again, for a subscriber that has
                                    just attached

The helper never decides anything.  It shows what it is told and reports what
it has; whether the window may be hidden behind the icon is the application's
call, made from the state this process reports.

    python3 -I -B pdanet_linux/ui/tray_helper.py APP_ID [ICON_DIR]
"""

from __future__ import annotations

import sys

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")

from gi.repository import AyatanaAppIndicator3 as AppIndicator  # noqa: E402

from .tray_protocol import (  # noqa: E402
    INTERFACE, MENU_ITEMS, OBJECT_PATH, TRAY_ICON, TRAY_ICON_FALLBACK, WATCHER, bus_name_for,
)
from gi.repository import Gio, GLib, Gtk  # noqa: E402

INTROSPECTION_XML = f"""
<node>
  <interface name="{INTERFACE}">
    <method name="SetStatus">
      <arg type="b" name="connected" direction="in"/>
      <arg type="s" name="text" direction="in"/>
    </method>
    <method name="Quit"/>
    <method name="ReportState"/>
    <signal name="State">
      <arg type="b" name="up"/>
    </signal>
    <signal name="Activate">
      <arg type="s" name="action"/>
    </signal>
  </interface>
</node>
"""


class Helper:
    """One indicator, told what to show and reporting what it has."""

    def __init__(self, app_id: str, icon_dir: str = "", title: str = "PdaNet") -> None:
        self.app_id = app_id
        #: The package's own icon folder.  It is only used when the tray icon
        #: is not in the system's themes, which happens with the installer
        #: that works without root and installs nothing into /usr/share.
        self.icon_dir = icon_dir
        self.title = title
        #: The name handed to the tray, decided once in ``_pick_icon``.
        self.icon_name = TRAY_ICON
        self.indicator = None
        self.bus: Gio.DBusConnection | None = None
        self.owner_id = 0
        self.registration_id = 0
        self.watch_id = 0
        #: True while a tray host is on the bus.  None until the first answer.
        self.up: bool | None = None
        self._connected = False
        self._text = "Not connected"
        #: Set once the name is known to be this process's.
        self.owned = False
        self.loop: GLib.MainLoop | None = None

    # ----------------------------------------------------------- lifetime

    def start(self) -> bool:
        """Take the bus name, export the interface and build the icon.

        Returns once the name is this process's.  False if another process
        already owns the name, which means a helper is already serving this
        application and this one has nothing to do.
        """
        self.loop = GLib.MainLoop()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if self.bus is None:
            return False

        node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        self.registration_id = self.bus.register_object(
            OBJECT_PATH, node.interfaces[0], self._on_method
        )
        if self.registration_id == 0:
            return False

        # The name is asked for before anything else is built, and the result
        # decides whether this process has a job.
        settled: list[bool] = []

        def on_acquired(_conn, _name) -> None:
            self.owned = True
            settled.append(True)

        def on_name_lost(_conn, _name) -> None:
            settled.append(False)

        self.owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION, bus_name_for(self.app_id),
            Gio.BusNameOwnerFlags.NONE, None, on_acquired, on_name_lost,
        )
        # Bus callbacks run on the loop, so it is run until the name question
        # is answered.
        while not settled:
            self.loop.get_context().iteration(True)
        if not settled[0]:
            self._unexport()
            return False

        self._build_indicator()
        self._apply_status(self._connected, self._text)

        # Whether a tray host is there is watched, not assumed once: a host
        # that goes away and comes back must be reported each time.
        self.watch_id = Gio.bus_watch_name(
            Gio.BusType.SESSION, WATCHER, Gio.BusNameWatcherFlags.NONE,
            self._on_host_appeared, self._on_host_vanished,
        )
        return True

    def run(self) -> None:
        self.loop.run()

    def stop(self) -> None:
        """Take the icon off the tray and let go of the bus name."""
        if self.watch_id:
            Gio.bus_unwatch_name(self.watch_id)
            self.watch_id = 0
        if self.indicator is not None:
            try:
                self.indicator.set_status(AppIndicator.IndicatorStatus.PASSIVE)
            except Exception:
                pass
            self.indicator = None
        self._unexport()

    def _unexport(self) -> None:
        if self.registration_id and self.bus is not None:
            try:
                self.bus.unregister_object(self.registration_id)
            except Exception:
                pass
        self.registration_id = 0
        if self.owner_id:
            Gio.bus_unown_name(self.owner_id)
            self.owner_id = 0

    # ------------------------------------------------------------ reporting

    def _set_up(self, up: bool) -> None:
        """Record whether the icon is on a tray, and tell the application."""
        if self.up == up:
            return
        self.up = up
        if self.indicator is not None:
            try:
                self.indicator.set_status(
                    AppIndicator.IndicatorStatus.ACTIVE if up
                    else AppIndicator.IndicatorStatus.PASSIVE
                )
            except Exception:
                pass
        self._emit("State", GLib.Variant("(b)", (up,)))

    def _emit(self, signal: str, parameters: GLib.Variant) -> None:
        if self.bus is None or not self.owned:
            return
        try:
            self.bus.emit_signal(None, OBJECT_PATH, INTERFACE, signal, parameters)
        except Exception:
            pass

    # --------------------------------------------------------------- D-Bus

    def _on_method(self, _conn, _sender, _path, iface, method, params, invocation):
        if method == "SetStatus":
            connected, text = params.unpack()
            self._apply_status(bool(connected), str(text))
            invocation.return_value(None)
        elif method == "ReportState":
            # A subscriber that has just attached has missed the last State
            # signal, so it asks and the signal is sent again.  The method
            # itself returns nothing, as its declaration says: returning a
            # value here did not match the declaration and stalled the caller.
            invocation.return_value(None)
            self._emit("State", GLib.Variant("(b)", (self.up is True,)))
        elif method == "Quit":
            invocation.return_value(None)
            # The reply is sent when this handler returns; the loop is ended
            # from an idle callback so it has left before the process does.
            GLib.idle_add(self._finish)
        else:
            invocation.return_dbus_error(f"{iface}.UnknownMethod", method)

    def _finish(self) -> bool:
        if self.loop is not None and self.loop.is_running():
            self.loop.quit()
        return False

    # -------------------------------------------------------------- status

    def _apply_status(self, connected: bool, text: str) -> None:
        self._connected = connected
        self._text = text
        if self.indicator is None:
            return
        # One icon for both states: a connected and a disconnected pair was
        # tried and could not be told apart at the panel's size.
        try:
            self.indicator.set_icon_full(self.icon_name, text)
        except Exception:
            pass

    # --------------------------------------------------------------- icon

    def _pick_icon(self) -> str:
        """Which icon name to hand the tray.

        The tray icon if the session's theme has it, else the application
        icon, else the system's.  Asked of the theme rather than assumed,
        because whether the package has been installed with its icons is
        exactly what this process cannot know.
        """
        try:
            theme = Gtk.IconTheme.get_default()
            if self.icon_dir:
                theme.append_search_path(self.icon_dir)
            if theme.has_icon(TRAY_ICON):
                return TRAY_ICON
            if theme.has_icon(TRAY_ICON_FALLBACK):
                return TRAY_ICON_FALLBACK
        except Exception:
            pass
        return "network-wireless"

    def _build_indicator(self) -> None:
        self.icon_name = self._pick_icon()
        # No theme path is handed over.  One was, in an earlier version: a
        # folder of our own that the host never looked inside.
        self.indicator = AppIndicator.Indicator.new(
            self.app_id, self.icon_name,
            AppIndicator.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_title(self.title)
        self.indicator.set_menu(self._build_menu())
        # PASSIVE until a tray host is known to be there: an icon is shown
        # only when something has said it will draw it.
        self.indicator.set_status(AppIndicator.IndicatorStatus.PASSIVE)

    def _build_menu(self) -> Gtk.Menu:
        menu = Gtk.Menu()
        for label, action in MENU_ITEMS:
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _item, which=action: self._activate(which))
            menu.append(item)
        menu.show_all()
        return menu

    def _activate(self, action: str) -> None:
        self._emit("Activate", GLib.Variant("(s)", (action,)))

    # --------------------------------------------------------------- host

    def _on_host_appeared(self, _conn, _name, _owner) -> None:
        self._set_up(True)

    def _on_host_vanished(self, _conn, _name) -> None:
        self._set_up(False)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: tray_helper.py APP_ID [ICON_DIR]", file=sys.stderr)
        return 2
    app_id = argv[1]
    icon_dir = argv[2] if len(argv) > 2 else ""
    helper = Helper(app_id, icon_dir)
    if not helper.start():
        # Another helper already serves this application.
        return 0
    try:
        helper.run()
    except KeyboardInterrupt:
        pass
    helper.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
