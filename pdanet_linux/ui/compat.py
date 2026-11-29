"""The few widgets that differ between the Ubuntu releases this runs on.

Ubuntu 22.04 ships GTK 4.6 and libadwaita 1.1; 24.04 and later ship newer
ones.  The program used four things that did not exist yet in the older
pair -- ``Adw.ToolbarView``, ``Adw.MessageDialog``, ``Gtk.UriLauncher`` and
``Adw.HeaderBar.set_show_title`` -- and the first of them stopped the main
window from being built at all on 22.04.  That was measured, not guessed:
the program was booted in a box that held nothing but the 22.04 libraries,
and it stopped at ``Adw.ToolbarView()``.  Every other call the program
makes was made on a real object in those same libraries and worked.

So each of the four has a function here.  On a release that has the widget,
the function returns it and nothing else changes: 24.04 and 26.04 get
exactly what they had.  On a release that does not, the function builds the
older equivalent from widgets that release does have.  The choice is made
once, when this module is loaded, and never again.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

#: Whether this release has the newer widgets.  A class is the one thing
#: that may be tested with ``hasattr``: for a method it answers wrongly in
#: PyGObject (it said ``Gtk.Label.set_wrap`` did not exist), so no method is
#: ever looked up that way in this module.
HAS_TOOLBAR_VIEW = hasattr(Adw, "ToolbarView")
HAS_MESSAGE_DIALOG = hasattr(Adw, "MessageDialog")
HAS_URI_LAUNCHER = hasattr(Gtk, "UriLauncher")


def make_toolbar() -> tuple[Gtk.Widget, object, object]:
    """A header bar above the content, the way ``Adw.ToolbarView`` does it.

    Returns ``(widget, set_content, add_top_bar)``.  With a toolbar view
    they are its own.  Without one the widget is a plain vertical box: the
    header is put at its top and the content after it, which is the whole of
    the layout that was asked of the toolbar view here.
    """
    if HAS_TOOLBAR_VIEW:
        view = Adw.ToolbarView()
        return view, view.set_content, view.add_top_bar

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    return box, box.append, box.prepend


def open_uri(parent: Gtk.Window, uri: str, on_error) -> None:
    """Hand a link to the desktop's default handler for it.

    ``Gtk.UriLauncher`` is used where it exists (GTK 4.10 and later): it
    takes the window for parenting and reports a failure to a callback.
    Where it does not, the link goes through ``Gio``'s own launcher, which
    is synchronous and raises ``GLib.Error``; the error is reported the same
    way, so it reaches the window and not only the terminal.

    ``Gtk.show_uri`` is deliberately not used.  It was measured on 24.04
    with a window that was not yet on screen: it crashed the process with a
    segmentation fault inside GTK, and Ubuntu put up its own crash dialog.
    """
    if HAS_URI_LAUNCHER:
        launcher = Gtk.UriLauncher.new(uri)

        def done(source, result) -> None:
            try:
                source.launch_finish(result)
            except GLib.Error as exc:
                on_error(exc.message)

        launcher.launch(parent, None, done)
        return

    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except GLib.Error as exc:
        on_error(exc.message)


def make_message_dialog(
    parent: Gtk.Window, heading: str, body: str
) -> tuple[Gtk.Window, object, object]:
    """A message dialog with an ``OK`` response.

    Returns ``(window, add_ok, present)``.  With ``Adw.MessageDialog`` they
    are its own.  Without it the dialog is GTK's, which takes the heading as
    its text and the body as its secondary text and is made modal and given
    the parent, as the libadwaita one would have been.

    The two differ in one thing that matters: the libadwaita dialog hides
    itself when a response is chosen, GTK's does not.  Measured on 22.04:
    after ``response(-5)`` GTK's dialog was still visible.  So the button
    here closes the dialog itself.
    """
    if HAS_MESSAGE_DIALOG:
        dialog = Adw.MessageDialog(transient_for=parent, heading=heading, body=body)
        return dialog, lambda: dialog.add_response("ok", "OK"), dialog.present

    dialog = Gtk.MessageDialog(
        transient_for=parent,
        modal=True,
        message_type=Gtk.MessageType.INFO,
        buttons=Gtk.ButtonsType.NONE,
        text=heading,
        secondary_text=body,
    )

    def add_ok() -> None:
        dialog.add_button("OK", Gtk.ResponseType.OK)
        # Clicking the button emits ``response``; this is what hides the dialog.
        dialog.connect("response", lambda _d, _r: dialog.destroy())

    return dialog, add_ok, dialog.present


def header_without_title(header) -> None:
    """Make a header bar show no title, on any release.

    ``set_show_title`` is libadwaita 1.4 and later.  A title widget of
    ``None`` gives the same result on every release, so this is the one of
    the four that needs no choice to be made.
    """
    header.set_title_widget(None)
