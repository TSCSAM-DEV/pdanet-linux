"""Status icon / tray support.

The icon itself lives in another process; see ``tray_helper.py`` for why.
This module starts that process, talks to it over the session bus, and
answers the one question the rest of the program asks: is there an icon on a
tray right now, so that the window may safely be hidden behind it?

What is measured, and what this design follows from:

* ``AyatanaAppIndicator3`` is the library GNOME's tray host lists, and it is
  bound to GTK3, so it cannot be loaded next to GTK4.
* The helper reports the truth about the icon: it says "up" when a tray host
  is on the bus and "not up" when there is none, and it is asked rather than
  assumed, because a host can appear or go away while the program runs.

Without the bridge packages the helper cannot start.  Nothing breaks then:
there is simply no tray, and the close button ends the program.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import gi

gi.require_version("Gio", "2.0")

from gi.repository import Gio, GLib  # noqa: E402

from ..util import icon_path  # noqa: E402
from .tray_protocol import INTERFACE, MENU_ITEMS, OBJECT_PATH, bus_name_for


class TrayIcon:
    """The program's side of the tray: starts the helper and talks to it."""

    def __init__(self, app_id: str, on_show, on_quit) -> None:
        self._app_id = app_id
        self._on_show = on_show
        self._on_quit = on_quit
        #: Called on the main loop whenever the icon's presence changes.
        self.on_presence_changed = None
        #: The package's own icon folder, for the helper to fall back on when
        #: the tray icon is not in the system's themes (a user-only install).
        app_icon = icon_path("app.png")
        self._icon_dir = app_icon.rpartition("/")[0] if app_icon else ""
        self._bus_name = bus_name_for(app_id)

        self._process: subprocess.Popen | None = None
        self._watcher = 0
        self._signal_subscription = 0
        #: The helper's stderr, kept so a helper that dies can say why.  Set
        #: here as well as in ``_start_helper`` because ``available`` may be
        #: asked before that method has had a chance to open it.
        self._helper_error: tempfile.TemporaryFile | None = None
        #: What the helper last reported.  None until it has reported.
        self._up: bool | None = None
        #: Why there is no helper, in plain words, when there is none.
        self.problem = ""
        # The state is kept so the helper can be told it when it comes up.
        self._state = (False, "")
        self._start_helper()

    # ------------------------------------------------------------ backend

    def _start_helper(self) -> None:
        """Launch the helper process and listen for what it reports."""
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if bus is None:
            self.problem = "no session bus"
            return

        self._signal_subscription = bus.signal_subscribe(
            self._bus_name, INTERFACE, None, OBJECT_PATH, None,
            Gio.DBusSignalFlags.NONE, self._on_helper_signal,
        )
        self._watcher = Gio.bus_watch_name(
            Gio.BusType.SESSION, self._bus_name, Gio.BusNameWatcherFlags.NONE,
            self._on_helper_appeared, self._on_helper_vanished,
        )

        # The helper needs to import its own package, and under -I nothing puts
        # that on the import path: not the script's directory, not -m with a
        # working directory, not PYTHONPATH -- all three were measured to fail
        # with ModuleNotFoundError.  So the package root is put on the path the
        # same way the program's own launcher does it, in the code itself.
        package_root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        bootstrap = (
            "import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from pdanet_linux.ui.tray_helper import main; raise SystemExit(main(sys.argv))"
        )
        self._helper_error = tempfile.TemporaryFile()
        try:
            self._process = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", bootstrap, package_root,
                 self._app_id, self._icon_dir],
                stdout=subprocess.DEVNULL,
                # Kept, not dropped: a helper that dies must be able to say
                # why.  It is read once the process has ended.
                stderr=self._helper_error,
                start_new_session=True,
            )
        except OSError as exc:
            self.problem = f"could not start the tray helper: {exc}"
            self._process = None

    # -------------------------------------------------------------- signals

    def _set_up(self, up: bool | None) -> None:
        """Record what the helper reported, and announce a change.

        The announcement goes through an idle callback: D-Bus callbacks run on
        the main loop, but the window this ends up showing must be touched
        from the same loop and after this handler has returned.
        """
        if self._up == up:
            return
        self._up = up
        if self.on_presence_changed is not None:
            callback = self.on_presence_changed
            GLib.idle_add(lambda: callback() or False)

    def _on_helper_signal(self, _conn, _sender, _path, _iface, signal, parameters) -> None:
        if signal == "State":
            self._set_up(bool(parameters.unpack()[0]))
        elif signal == "Activate":
            action = str(parameters.unpack()[0])
            if action == "quit":
                self._on_quit()
            else:
                self._on_show()

    def _on_helper_appeared(self, _conn, _name, _owner) -> None:
        # A helper that is already running reports its state once asked, so a
        # program started after it does not have to wait for a change.
        self._push_state()
        self._ask_state()

    def _on_helper_vanished(self, _conn, _name) -> None:
        # No helper, so no icon; the window must not hide behind nothing.
        self._set_up(None)

    # ---------------------------------------------------------------- state

    def _push_state(self) -> None:
        connected, text = self._state
        self._call("SetStatus", GLib.Variant("(bs)", (connected, text)))

    def _ask_state(self) -> None:
        # The helper reports on every change; a fresh subscriber has missed the
        # last one, so it is asked.  The helper answers by sending State again.
        self._call("ReportState", None)

    def _call(self, method: str, parameters) -> None:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if bus is None:
            return
        bus.call(
            self._bus_name, OBJECT_PATH, INTERFACE, method, parameters,
            None, Gio.DBusCallFlags.NONE, -1, None, self._on_call_done, method,
        )

    def _on_call_done(self, _source, result, method) -> None:
        try:
            _source.call_finish(result)
        except GLib.Error:
            # The helper may have gone between the question and the answer.
            if method == "ReportState":
                self._set_up(None)

    # ------------------------------------------------------------------ api

    @property
    def backend(self) -> str:
        return "AyatanaAppIndicator3 (helper process)"

    @property
    def built(self) -> bool:
        """A helper process was started and has not exited."""
        return self._process is not None and self._process.poll() is None

    def _read_helper_error(self) -> str:
        """Whatever the helper wrote to stderr, for ``problem``.

        The file is kept while the helper lives, so this is only read once
        the process has ended -- a running helper's stderr is still open and
        reading it would race the writes.  It is a diagnostic, not a
        contract: anything unreadable is reported as nothing.
        """
        handle = getattr(self, "_helper_error", None)
        if handle is None:
            return ""
        try:
            handle.seek(0)
            text = handle.read()
        except (OSError, ValueError):
            return ""
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        return text.strip()

    def _helper_has_died(self) -> bool:
        """True when the helper process ended, and record why.

        A helper that cannot import its GTK3 libraries exits within a second
        of being started, and nothing used to notice: the icon simply never
        appeared, ``problem`` stayed empty, and the only copy of the reason
        was an unread temporary file.  The close button then fell back to
        quitting, which is correct, but the user was never told why there was
        no tray.
        """
        if self._process is None:
            return True
        if self._process.poll() is None:
            return False
        if not self.problem:
            detail = self._read_helper_error()
            self.problem = (
                f"the tray helper exited (code {self._process.returncode})"
                + (f": {detail.splitlines()[-1]}" if detail else "")
            )
        return True

    @property
    def available(self) -> bool:
        """There is an icon on a tray, so hiding the window is safe.

        Hiding the only window behind an icon nobody can see would strand the
        user with a running program and no way back, so the close button asks
        this first.  It is the helper's report, nothing else: the earlier
        design trusted a library's ``connected`` property, which read True on
        a desktop where no icon was ever shown.

        A helper that has died is never available, whatever it reported
        before it went: its last word cannot be trusted once it is gone.
        """
        if self._helper_has_died():
            return False
        return self._up is True

    def set_status(self, connected: bool, tooltip: str = "") -> None:
        """Show the link's state on the icon.

        The state is kept even when there is no helper yet, so that one
        appearing later is brought up to date without being told twice.
        """
        text = tooltip or ("Connected" if connected else "Not connected")
        self._state = (connected, text)
        if self._up is not None or self.built:
            self._push_state()

    def attach_actions(self, action_group) -> None:
        """Register the tray menu's actions on the application.

        The helper reports ``open`` and ``quit`` over the bus; these actions
        exist so the same two things can be invoked by name, as the
        application's own menu and accelerators do.
        """
        for name, callback in (("tray-show", self._on_show), ("tray-quit", self._on_quit)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda *_a, cb=callback: cb())
            action_group.add_action(action)

    def destroy(self) -> None:
        """Tell the helper to end, and make sure it does."""
        if self._watcher:
            Gio.bus_unwatch_name(self._watcher)
            self._watcher = 0
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if self._signal_subscription and bus is not None:
            bus.signal_unsubscribe(self._signal_subscription)
            self._signal_subscription = 0
        process = self._process
        self._process = None
        self._up = None
        if process is None:
            return
        if bus is not None:
            bus.call(
                self._bus_name, OBJECT_PATH, INTERFACE, "Quit", None,
                None, Gio.DBusCallFlags.NONE, -1, None, None, None,
            )
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()


def backend_available() -> bool:
    """Can this machine run the tray helper at all?

    Checked without loading GTK3 into this process, which is impossible here:
    a child is asked whether the two namespaces import.
    """
    probe = (
        "import gi; gi.require_version('Gtk', '3.0'); "
        "gi.require_version('AyatanaAppIndicator3', '0.1')"
    )
    try:
        done = subprocess.run([sys.executable, "-I", "-c", probe],
                              capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0
