"""The About window.

It is built by hand rather than with ``Adw.AboutWindow``, and that is the
whole point.  The ready-made window always carries eight pages -- About,
What's New, Details, Troubleshooting, Debugging Information, Credits, Legal
and Acknowledgements -- and lets a program add to them but never take any
away.  The author's links were asked to live here, in place of the stock
Details and Credits pages, so only a window of our own can show exactly that
and nothing else.

What it shows, top to bottom: the application icon, its name and version, a
one-sentence description, the author's cards, and the licence.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gtk  # noqa: E402

from .. import __version__  # noqa: E402
from ..util import icon_path  # noqa: E402
from .compat import header_without_title, make_message_dialog, make_toolbar, open_uri  # noqa: E402

#: The author, as the window credits them.
AUTHOR = "tscsam"

#: Where to find the author, in the order the cards are shown.  Each card
#: carries its destination's own avatar so the four are told apart at a glance.
#: The companion Android app's site is deliberately absent: this is a program
#: of its own, and its own window should not send anyone off to a different
#: product.  That the companion app is required belongs in the release
#: description (metainfo, package description, README), which is read before
#: installing rather than from inside the running program.
AUTHOR_LINKS = (
    ("Telegram", "t.me/tscsam", "https://t.me/tscsam", "link-telegram.png"),
    ("YouTube", "youtube.com/@tscsam", "https://youtube.com/@tscsam", "link-youtube.png"),
    ("GitHub", "github.com/TSCSAM-DEV", "https://github.com/TSCSAM-DEV", "link-github.png"),
    ("WebSite", "digitkey.online", "https://digitkey.online", "link-website.png"),
)

#: What the program is, in one sentence.  The companion app is named here as
#: something the phone runs; it is not linked.
DESCRIPTION = (
    "Share your phone's internet connection with your Linux desktop over "
    "USB, using the PdaNet+ app for Android."
)

#: Shown at the bottom.  The licence text itself is the package's, in
#: /usr/share/doc; this line only names it.
LICENCE = "Released under the MIT licence."


class AboutWindow(Adw.Window):
    """A one-page About window: the program, its author, and nothing else."""

    def __init__(self, parent: Gtk.Window | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.set_title("About PdaNet for Linux")
        self.set_default_size(420, 0)
        self.set_resizable(False)
        self.set_modal(True)
        # Close must *hide*, never destroy.  ``window.py`` keeps this window
        # and shows the same one again; without this the first close destroys
        # it and the next ``present()`` is a no-op on a dead object.  Measured
        # on GTK 4.14 with the window kept: the first close hid it, the
        # second close left it visible, and GTK warned "A window is shown
        # after it has been destroyed".  With this set, three open/close
        # cycles in a row each hid it and each re-presented it.
        self.set_hide_on_close(True)
        if parent is not None:
            self.set_transient_for(parent)

        self.link_rows: list[Adw.ActionRow] = []
        self._build_ui()

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        # A toolbar view on 24.04 and later, a plain box on 22.04 (ui/compat.py).
        toolbar, set_content, add_top_bar = make_toolbar()
        header = Adw.HeaderBar()
        header_without_title(header)
        add_top_bar(header)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_max_content_height(560)
        scroller.set_propagate_natural_height(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(420)
        clamp.set_tightening_threshold(360)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.set_margin_top(8)
        content.set_margin_bottom(24)
        content.set_margin_start(18)
        content.set_margin_end(18)

        content.append(self._build_header())
        content.append(self._build_links())
        content.append(self._build_footer())

        clamp.set_child(content)
        scroller.set_child(clamp)
        set_content(scroller)
        self.set_content(toolbar)

    def _build_header(self) -> Gtk.Widget:
        """The icon, the name, the version, and what the program is."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        path = icon_path("app.png")
        icon = Gtk.Image.new_from_file(path) if path else Gtk.Image.new_from_icon_name(
            "io.github.pdanet_linux"
        )
        icon.set_pixel_size(96)
        icon.set_halign(Gtk.Align.CENTER)
        box.append(icon)

        name = Gtk.Label(label="PdaNet for Linux")
        name.add_css_class("about-name")
        name.set_halign(Gtk.Align.CENTER)
        box.append(name)

        version = Gtk.Label(label=f"Version {__version__}")
        version.add_css_class("about-version")
        version.set_halign(Gtk.Align.CENTER)
        box.append(version)

        description = Gtk.Label(label=DESCRIPTION)
        description.add_css_class("about-description")
        description.set_halign(Gtk.Align.CENTER)
        description.set_justify(Gtk.Justification.CENTER)
        description.set_wrap(True)
        description.set_max_width_chars(38)
        box.append(description)

        return box

    def _build_links(self) -> Gtk.Widget:
        """The author's cards.

        Built the way the rest of the program is -- a ``PreferencesGroup`` of
        activatable ``ActionRow``s -- so they look here exactly as they did on
        the main window, which is what was asked for.
        """
        group = Adw.PreferencesGroup()
        group.set_title("Developer")
        group.set_description(f"Built by {AUTHOR}. Reach out any time:")

        for title, subtitle, uri, artwork in AUTHOR_LINKS:
            row = Adw.ActionRow()
            row.set_title(title)
            row.set_subtitle(subtitle)
            row.add_css_class("link-row")
            row.set_activatable(True)
            row.set_tooltip_text(uri)

            avatar_path = icon_path(artwork)
            if avatar_path:
                avatar = Gtk.Image.new_from_file(avatar_path)
            else:
                # The PNGs ship with the package; if one is missing the row is
                # still usable, so fall back to the theme rather than dropping
                # the link.
                avatar = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
            avatar.set_pixel_size(40)
            avatar.set_valign(Gtk.Align.CENTER)
            avatar.add_css_class("link-avatar")
            row.add_prefix(avatar)

            chevron = Gtk.Image.new_from_icon_name("go-next-symbolic")
            chevron.set_pixel_size(16)
            chevron.set_valign(Gtk.Align.CENTER)
            chevron.add_css_class("link-chevron")
            row.add_suffix(chevron)

            row.connect("activated", lambda _row, target=uri: self._open_uri(target))
            group.add(row)
            self.link_rows.append(row)

        return group

    def _build_footer(self) -> Gtk.Widget:
        licence = Gtk.Label(label=LICENCE)
        licence.add_css_class("about-licence")
        licence.set_halign(Gtk.Align.CENTER)
        licence.set_wrap(True)
        return licence

    # -------------------------------------------------------------- actions

    def _open_uri(self, uri: str) -> None:
        """Hand a link to the desktop's default handler for it.

        Which launcher is used depends on the release and is decided in
        ``ui/compat.py``; every path reports a failure to the window rather
        than letting it vanish into the terminal.
        """
        open_uri(self, uri, lambda message: self._show_error("Could not open the link", f"{uri}\n\n{message}"))

    def _show_error(self, heading: str, body: str) -> None:
        dialog, add_ok, present = make_message_dialog(self, heading, body)
        add_ok()
        present()
