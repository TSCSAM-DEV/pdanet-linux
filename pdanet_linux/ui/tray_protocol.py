"""What the application and the tray helper need to agree on.

A file of its own, and a plain one, because of who imports it.  The
application runs on GTK4; the helper in ``tray_helper.py`` runs on GTK3; and
GTK3 and GTK4 cannot both be loaded into one process.  So the application
cannot import the helper to read these names -- measured: it fails at once
with "Namespace Gtk is already loaded with version 4.0".  This module loads
nothing, so both sides can import it.
"""

#: The interface the helper exports on the session bus.
INTERFACE = "io.github.pdanet_linux.Tray"

#: Where the helper exports it.
OBJECT_PATH = "/io/github/pdanet_linux/Tray"

#: The watcher every StatusNotifier host owns.
WATCHER = "org.kde.StatusNotifierWatcher"

#: The two tray menu items, in order.  A tray menu is read at a glance, so it
#: is two items and no more.  (label, the action the helper reports)
MENU_ITEMS = (
    ("Open PdaNet", "open"),
    ("Exit", "quit"),
)

#: The name of the tray icon.  It is a *name* and not a path on purpose: the
#: tray host asks the session's icon theme for it.  Given a path, as 1.0.5
#: did, the host found nothing and drew the system's generic globe.
#:
#: The ``-symbolic`` suffix is what makes the icon follow the theme.  The tray
#: host asks the theme for a symbolic icon only under a name that ends so, and
#: only then takes the colour from the panel: light on a dark bar, dark on a
#: light one.  Named without it (1.0.6), the icon was drawn in the one colour
#: baked into its file -- near-black, which a dark bar made invisible.
TRAY_ICON = "pdanet-tray-symbolic"

#: What to show if the tray icon is not in any theme: the icon the package
#: ships beside its own program.  It is a full-colour tile and too detailed
#: for the panel, but it is this program's and not a generic globe.
TRAY_ICON_FALLBACK = "io.github.pdanet_linux"


def bus_name_for(app_id: str) -> str:
    """The bus name the helper owns for ``app_id``."""
    return f"{app_id}.Tray"
