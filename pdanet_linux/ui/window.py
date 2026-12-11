"""The main application window.

Layout follows the Windows client: one prominent status area, a connect
button, the detected device, and a details panel that stays out of the way
until the tunnel is up.
"""

from __future__ import annotations

import time
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from .. import __app_name__  # noqa: E402
from .about import AboutWindow  # noqa: E402
from .compat import make_message_dialog, make_toolbar  # noqa: E402
from ..core.adb import AdbError, Device  # noqa: E402
from ..core.manager import ConnectionManager, State, Status  # noqa: E402
from ..util import (  # noqa: E402
    apk_candidates,
    format_bytes,
    format_duration,
    icon_path,
)

class MainWindow(Adw.ApplicationWindow):
    """The one and only window."""

    def __init__(self, manager: ConnectionManager, **kwargs) -> None:
        super().__init__(**kwargs)
        self.manager = manager
        self._devices: list[Device] = []
        self._connected_at: float | None = None
        self._last_status: Status | None = None
        self._tick_source: int | None = None
        self._refreshing = False
        self.about_window: AboutWindow | None = None

        self.set_title(__app_name__)
        self.set_default_size(460, 620)
        self.set_resizable(True)

        self._build_ui()
        self.manager.add_listener(self._on_status_changed)
        self._on_status_changed(self.manager.status)
        self._refresh_devices()
        self._start_ticker()

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        # A toolbar view on 24.04 and later, a plain box on 22.04, where the
        # toolbar view does not exist yet (see ui/compat.py).
        toolbar, set_content, add_top_bar = make_toolbar()

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)

        menu_button = Gtk.MenuButton()
        menu_button.set_icon_name("open-menu-symbolic")
        menu_button.set_tooltip_text("Main menu")
        menu = Gtk.Popover()
        menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        menu_box.set_margin_top(6)
        menu_box.set_margin_bottom(6)
        menu_box.set_margin_start(6)
        menu_box.set_margin_end(6)

        about_item = Gtk.Button(label="About PdaNet for Linux")
        about_item.add_css_class("flat")
        about_item.connect("clicked", lambda *_: self._on_about_clicked())
        menu_box.append(about_item)

        # A separator, so Exit reads as the end of the menu rather than as
        # another thing to do.  The closing button only hides the window while
        # the tray keeps the app reachable, so without this item a user whose
        # desktop has a tray would have no way left to stop the program from
        # its own window.
        exit_separator = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        menu_box.append(exit_separator)

        exit_item = Gtk.Button(label="Exit")
        exit_item.add_css_class("flat")
        exit_item.connect("clicked", self._on_exit_clicked)
        menu_box.append(exit_item)

        menu.set_child(menu_box)
        menu_button.set_popover(menu)
        self.menu_button = menu_button
        header.pack_end(menu_button)

        add_top_bar(header)

        # Main scrollable content.
        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(520)
        clamp.set_tightening_threshold(400)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.set_margin_top(18)
        content.set_margin_bottom(24)
        content.set_margin_start(18)
        content.set_margin_end(18)

        content.append(self._build_status_card())
        content.append(self._build_connect_area())
        content.append(self._build_device_section())
        content.append(self._build_details_section())

        clamp.set_child(content)
        scroller.set_child(clamp)
        set_content(scroller)

        self.set_content(toolbar)

        css = Gtk.CssProvider()
        from ..util import css_path

        path = css_path()
        if path:
            css.load_from_path(path)
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.add_provider_for_display(
                    display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )

    def _build_status_card(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("card")
        card.add_css_class("status-card")

        self.status_icon = Gtk.Image()
        self.status_icon.set_pixel_size(64)
        self.status_icon.add_css_class("status-icon")
        self.status_icon.add_css_class("idle")
        self.status_icon.set_halign(Gtk.Align.CENTER)
        card.append(self.status_icon)

        self.status_title = Gtk.Label(label="Not connected")
        self.status_title.add_css_class("status-title")
        self.status_title.set_halign(Gtk.Align.CENTER)
        self.status_title.set_wrap(True)
        card.append(self.status_title)

        self.status_subtitle = Gtk.Label(
            label="Connect your phone by USB to get started."
        )
        self.status_subtitle.add_css_class("status-subtitle")
        self.status_subtitle.set_halign(Gtk.Align.CENTER)
        self.status_subtitle.set_wrap(True)
        self.status_subtitle.set_justify(Gtk.Justification.CENTER)
        card.append(self.status_subtitle)

        self.progress = Gtk.ProgressBar()
        self.progress.set_visible(False)
        self.progress.set_pulse_step(0.15)
        card.append(self.progress)

        return card

    def _build_connect_area(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        self.connect_button = Gtk.Button(label="Connect")
        self.connect_button.add_css_class("suggested-action")
        self.connect_button.add_css_class("big-connect-button")
        self.connect_button.connect("clicked", self._on_connect_clicked)
        box.append(self.connect_button)

        # There is no proxy switch: the app presents itself as a network card
        # and only starts when the phone is really sharing its connection.
        self.gate_hint = Gtk.Label(
            label="Starts when USB tethering is on or you join the PdaNet hotspot."
        )
        self.gate_hint.add_css_class("gate-hint")
        self.gate_hint.set_halign(Gtk.Align.CENTER)
        self.gate_hint.set_wrap(True)
        self.gate_hint.set_justify(Gtk.Justification.CENTER)
        box.append(self.gate_hint)

        return box

    def _build_device_section(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup()
        group.set_title("Device")

        self.device_row = Adw.ActionRow()
        self.device_row.set_title("No device detected")
        self.device_row.set_subtitle("Plug in your phone and enable USB debugging")

        self.device_icon = Gtk.Image.new_from_icon_name("phone-symbolic")
        self.device_icon.set_pixel_size(28)
        self.device_row.add_prefix(self.device_icon)

        self.device_pill = Gtk.Label(label="—")
        self.device_pill.add_css_class("pill")
        self.device_pill.add_css_class("warn")
        self.device_pill.set_valign(Gtk.Align.CENTER)
        self.device_row.add_suffix(self.device_pill)

        self.refresh_button = Gtk.Button()
        self.refresh_button.set_icon_name("view-refresh-symbolic")
        self.refresh_button.add_css_class("flat")
        self.refresh_button.add_css_class("circular")
        self.refresh_button.set_valign(Gtk.Align.CENTER)
        self.refresh_button.set_tooltip_text("Scan for devices")
        self.refresh_button.connect("clicked", lambda *_: self._refresh_devices())
        self.device_row.add_suffix(self.refresh_button)

        group.add(self.device_row)

        self.install_row = Adw.ActionRow()
        self.install_row.set_title("Install the PdaNet+ app")
        self.install_row.set_subtitle("Push PdaNet.apk to the connected phone")
        self.install_row.set_visible(False)
        install_button = Gtk.Button(label="Install")
        install_button.add_css_class("flat")
        install_button.connect("clicked", lambda *_: self._install_apk())
        self.install_row.add_suffix(install_button)
        group.add(self.install_row)

        return group

    def _build_details_section(self) -> Gtk.Widget:
        self.details_group = Adw.PreferencesGroup()
        self.details_group.set_title("Connection")
        self.details_group.set_visible(False)

        self.row_interface = Adw.ActionRow()
        self.row_interface.set_title("Network card")
        # GNOME Settings filters TUN devices out of its Network panel, which
        # makes a working card look absent.  Say so here, and offer the one
        # graphical editor that does list it.
        self.row_interface.set_subtitle("Hidden in GNOME Settings")
        self.interface_value = Gtk.Label(label="—")
        self.interface_value.add_css_class("mono")
        self.row_interface.add_suffix(self.interface_value)

        self.interface_edit = Gtk.Button(icon_name="emblem-system-symbolic")
        self.interface_edit.add_css_class("flat")
        self.interface_edit.set_tooltip_text("Open the network connection editor")
        self.interface_edit.connect("clicked", self._open_connection_editor)
        self.interface_edit.set_visible(False)
        self.row_interface.add_suffix(self.interface_edit)
        self.details_group.add(self.row_interface)

        self.row_device = Adw.ActionRow()
        self.row_device.set_title("Phone")
        self.device_value = Gtk.Label(label="—")
        self.row_device.add_suffix(self.device_value)
        self.details_group.add(self.row_device)

        self.row_link = Adw.ActionRow()
        self.row_link.set_title("Link")
        self.link_value = Gtk.Label(label="—")
        self.link_value.add_css_class("mono")
        self.row_link.add_suffix(self.link_value)
        self.details_group.add(self.row_link)

        self.row_uptime = Adw.ActionRow()
        self.row_uptime.set_title("Connected for")
        self.uptime_value = Gtk.Label(label="—")
        self.uptime_value.add_css_class("mono")
        self.row_uptime.add_suffix(self.uptime_value)
        self.details_group.add(self.row_uptime)

        self.row_traffic = Adw.ActionRow()
        self.row_traffic.set_title("Traffic")
        self.traffic_value = Gtk.Label(label="—")
        self.traffic_value.add_css_class("mono")
        self.row_traffic.add_suffix(self.traffic_value)
        self.details_group.add(self.row_traffic)

        self.row_conns = Adw.ActionRow()
        self.row_conns.set_title("Connections")
        self.conns_value = Gtk.Label(label="—")
        self.conns_value.add_css_class("mono")
        self.row_conns.add_suffix(self.conns_value)
        self.details_group.add(self.row_conns)

        return self.details_group

    # ------------------------------------------------------------- actions

    def _on_connect_clicked(self, _button: Gtk.Button) -> None:
        status = self.manager.status
        if status.state in (State.CONNECTED, State.CONNECTING, State.CHECKING):
            self.manager.disconnect_async()
        elif status.state is State.DISCONNECTING:
            return
        else:
            self.manager.connect_async()

    def _refresh_devices(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        self.refresh_button.set_sensitive(False)
        self.device_row.set_subtitle("Scanning…")

        def done(devices: list[Device]) -> None:
            GLib.idle_add(self._apply_devices, devices)

        self.manager.scan_devices_async(done)

    def _apply_devices(self, devices: list[Device]) -> bool:
        self._refreshing = False
        self.refresh_button.set_sensitive(True)
        self._devices = devices

        usable = [d for d in devices if d.is_usable]
        unauthorized = [d for d in devices if d.is_unauthorized]

        if usable:
            device = usable[0]
            self.device_row.set_title(device.display_name)
            self.device_row.set_subtitle(device.serial)
            # "Ready" must mean the phone is actually sharing its connection,
            # not merely that adb can see it.  A plugged-in phone with
            # tethering off is reachable but useless, and saying "Ready" there
            # is what made Connect look broken.
            readiness = self.manager.status.readiness
            if self.manager.status.state is State.CONNECTED:
                # The tunnel is up, so the phone is definitely sharing.
                self._set_pill("Ready", "ok")
            elif readiness is not None and readiness.ready:
                self._set_pill("Ready", "ok")
            elif readiness is not None:
                self._set_pill("No tethering", "warn")
            else:
                self._set_pill("Detected", "warn")
            self.device_icon.set_from_icon_name("phone-symbolic")
            self.install_row.set_visible(
                not self.manager.adb.is_pdanet_installed(device.serial)
            )
        elif unauthorized:
            self.device_row.set_title("Phone needs authorisation")
            self.device_row.set_subtitle(
                "Unlock the phone and accept the USB debugging prompt"
            )
            self._set_pill("Blocked", "warn")
            self.install_row.set_visible(False)
        else:
            self.device_row.set_title("No device detected")
            self.device_row.set_subtitle(
                "Plug in your phone and enable USB debugging"
            )
            self._set_pill("—", "warn")
            self.install_row.set_visible(False)

        self._sync_connect_button(self.manager.status)
        return False

    def _set_pill(self, text: str, style: str) -> None:
        self.device_pill.set_label(text)
        for name in ("ok", "warn", "err"):
            self.device_pill.remove_css_class(name)
        self.device_pill.add_css_class(style)

    def _open_connection_editor(self, _button: Gtk.Button | None = None) -> None:
        """Open the editor that *does* list the TUN connection.

        GNOME Settings hides TUN devices, so a user who looks there sees no
        card and concludes the tunnel is fake.  ``nm-connection-editor`` is
        the standard NetworkManager tool that lists every connection, and it
        ships with the same package as the applet on most desktops.  If it is
        not installed, fall back to a message naming the terminal command.

        The button argument is accepted because GTK passes the emitting widget
        to every ``clicked`` handler; without it the click raises TypeError and
        the button does nothing visible.
        """
        import shutil
        import subprocess

        editor = shutil.which("nm-connection-editor")
        if editor is None:
            self._show_error(
                "Connection editor not installed",
                "Run 'nmcli connection show pdanet' in a terminal, or install "
                "nm-connection-editor to see the card graphically.",
            )
            return
        try:
            subprocess.Popen(
                [editor],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._show_error("Could not open the editor", str(exc))

    def _install_apk(self) -> None:
        apks = apk_candidates()
        if not apks:
            self._show_error(
                "No APK found",
                "Place PdaNet.apk next to the app or in ~/Downloads.",
            )
            return
        device = next((d for d in self._devices if d.is_usable), None)
        if device is None:
            self._show_error("No device", "Connect a phone first.")
            return

        apk = apks[0]

        def worker() -> None:
            try:
                ok = self.manager.adb.install(device.serial, apk)
            except AdbError as exc:
                GLib.idle_add(self._show_error, "Installation failed", str(exc))
                return
            GLib.idle_add(self._after_install, ok)

        import threading

        threading.Thread(target=worker, daemon=True).start()

    def _after_install(self, ok: bool) -> bool:
        if ok:
            self.install_row.set_visible(False)
            self._refresh_devices()
        else:
            self._show_error(
                "Installation failed",
                "The phone rejected the APK. Check that unknown sources are allowed.",
            )
        return False

    def _on_exit_clicked(self, _button: Gtk.Button) -> None:
        """Stop the program from its own menu.

        A button inside a popover does not close it, and the exit happens on
        the next main loop turn, so the popover is dismissed first: otherwise
        a quit that is refused for some reason leaves the menu hanging over a
        window that is still there.  The action lives on the application, so
        the menu item, the tray item and Ctrl+Q all end the same way.
        """
        self.menu_button.popdown()
        self.get_application().activate_action("quit", None)

    def _on_about_clicked(self) -> None:
        """Open About, and dismiss the menu it was chosen from.

        The menu is a plain ``Gtk.Popover`` full of ``Gtk.Button``s, not of
        ``Gtk.ModelButton``s, so GTK does not close it when one is clicked --
        only the Exit item did, because it pops down by hand.  The result was
        a menu left hanging over the window after About had opened, which the
        user reported.  The popdown comes first, as it does for Exit: a
        window presented while the popover is still up would take the focus
        and leave the popover to close on a later, unpredictable turn.
        """
        self.menu_button.popdown()
        self._show_about()

    def _show_about(self) -> None:
        """Open the About window.

        It is our own window rather than ``Adw.AboutWindow``: the ready-made
        one always shows eight pages and cannot be made to show fewer, and the
        author's cards were asked to take the place of its Details and Credits
        pages.

        The window is built once and kept.  Measured: closing it does not
        destroy it, it only hides it, so dropping the reference on close would
        leave a live window that nobody holds, and every visit to the menu
        would add another.  Kept, the same window is simply shown again.
        """
        if self.about_window is None:
            self.about_window = AboutWindow(parent=self)
        self.about_window.present()
        # Open with no card focused.  Measured: the first card takes keyboard
        # focus the moment the window is shown and then carries a focus ring
        # before the user has done anything, which reads as a selection.  The
        # focus has to be cleared after ``present``, not before it: cleared in
        # the constructor it was simply handed back on show.  The cards stay
        # focusable, so Tab and the arrow keys still reach them.
        self.about_window.set_focus(None)

    def _show_error(self, heading: str, body: str) -> None:
        dialog, add_ok, present = make_message_dialog(self, heading, body)
        add_ok()
        present()

    # ------------------------------------------------------------ status

    def _on_status_changed(self, status: Status) -> None:
        GLib.idle_add(self._apply_status, status)

    def _apply_status(self, status: Status) -> bool:
        self._last_status = status

        icon_name = "network-offline-symbolic"
        icon_class = "idle"
        title = "Not connected"
        subtitle = "Connect your phone by USB to get started."
        title_class = ""

        if status.state is State.CHECKING:
            title = "Checking the phone…"
            subtitle = status.message or "Looking for USB tethering"
            icon_name = "system-search-symbolic"
        elif status.state is State.CONNECTING:
            title = "Connecting…"
            subtitle = status.message or "Setting up the USB tunnel"
            icon_name = "network-transmit-receive-symbolic"
        elif status.state is State.CONNECTED:
            if status.error:
                # Connected in the sense that the link is up, but the manager
                # has found something that stops traffic from using the card.
                # Saying "Connected" alone would be the lie that costs hours:
                # it is exactly the state the user reported as "no internet".
                title = "Connected, but not routing"
                subtitle = status.error
                icon_name = "dialog-warning-symbolic"
                icon_class = ""
                title_class = "error"
            else:
                title = "Connected"
                if status.nic is not None:
                    subtitle = (
                        f"Sharing the phone's connection through the "
                        f"{status.nic.interface} network card"
                    )
                else:
                    subtitle = status.message
                icon_name = "network-wireless-signal-excellent-symbolic"
                icon_class = ""
                title_class = "connected"
        elif status.state is State.DISCONNECTING:
            title = "Disconnecting…"
            subtitle = "Closing the tunnel"
            icon_name = "network-offline-symbolic"
        elif status.state is State.ERROR:
            title = "Connection problem"
            subtitle = status.error or status.message
            icon_name = "dialog-warning-symbolic"
            icon_class = ""
            title_class = "error"

        self.status_title.set_label(title)
        self.status_title.remove_css_class("connected")
        self.status_title.remove_css_class("error")
        if title_class:
            self.status_title.add_css_class(title_class)
        self.status_subtitle.set_label(subtitle)

        self.status_icon.set_from_icon_name(icon_name)
        self.status_icon.remove_css_class("idle")
        if icon_class:
            self.status_icon.add_css_class(icon_class)

        busy = status.state in (State.CHECKING, State.CONNECTING,
                                State.DISCONNECTING)
        self.progress.set_visible(busy)

        self._sync_connect_button(status)
        self._update_details(status)
        self._refresh_device_pill(status)
        return False

    def _refresh_device_pill(self, status: Status) -> None:
        """Keep the device badge in step with the current readiness.

        The badge is set when the device list is scanned, but readiness is
        re-evaluated on every status change, so it has to be updated here
        too.  Otherwise a phone that starts tethering keeps saying
        "No tethering" until the user presses refresh.
        """
        if not any(d.is_usable for d in self._devices):
            return
        readiness = status.readiness
        if status.state is State.CONNECTED:
            self._set_pill("Ready", "ok")
        elif readiness is not None and readiness.ready:
            self._set_pill("Ready", "ok")
        elif readiness is not None:
            self._set_pill("No tethering", "warn")
        else:
            self._set_pill("Detected", "warn")

    def _sync_connect_button(self, status: Status) -> None:
        state = status.state
        if state in (State.CONNECTED, State.CONNECTING, State.CHECKING):
            self.connect_button.set_label(
                "Disconnect" if state is State.CONNECTED else "Cancel"
            )
            self.connect_button.remove_css_class("suggested-action")
            self.connect_button.add_css_class("destructive-action")
        else:
            has_device = any(d.is_usable for d in self._devices)
            self.connect_button.set_label("Connect")
            self.connect_button.remove_css_class("destructive-action")
            self.connect_button.add_css_class("suggested-action")
            # After an error the user may have just enabled tethering, so keep
            # the button live for a retry even if the last scan came up empty.
            self.connect_button.set_sensitive(
                has_device or state in (State.DISCONNECTED, State.ERROR)
            )
        self.gate_hint.set_visible(state is not State.CONNECTED)

    def _update_details(self, status: Status) -> None:
        connected = status.state is State.CONNECTED and status.info is not None
        self.details_group.set_visible(connected)
        if not connected:
            self._connected_at = None
            return

        info = status.info
        assert info is not None
        if self._connected_at is None:
            self._connected_at = info.established_at

        nic = status.nic
        if nic is not None:
            self.interface_value.set_label(f"{nic.interface}  {nic.address}")
            self.interface_edit.set_visible(True)
        else:
            self.interface_value.set_label(info.link)
            self.interface_edit.set_visible(False)
        self.device_value.set_label(info.device_name)
        self.link_value.set_label(
            f"{info.link}  (adb :{info.host_port})"
        )
        self.traffic_value.set_label(
            f"{format_bytes(status.bytes_up)} ↑   {format_bytes(status.bytes_down)} ↓"
        )
        self.conns_value.set_label(str(status.connections))
        self._update_uptime()

    def _update_uptime(self) -> None:
        if self._connected_at is None:
            return
        self.uptime_value.set_label(
            format_duration(time.time() - self._connected_at)
        )

    def _start_ticker(self) -> None:
        def tick() -> bool:
            self._update_uptime()
            return True

        self._tick_source = GLib.timeout_add_seconds(1, tick)

    # ------------------------------------------------------------ closing

    def close_requested(self) -> bool:
        if self._tick_source is not None:
            GLib.source_remove(self._tick_source)
            self._tick_source = None
        self.manager.remove_listener(self._on_status_changed)
        return False
