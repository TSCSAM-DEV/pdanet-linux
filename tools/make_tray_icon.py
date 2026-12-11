#!/usr/bin/env python3
"""Draw the icon the tray shows for this program.

The top panel does not show the application's full-colour tile well: it is
16-24px high and sits beside single-colour system icons, so a blue square with
a phone and a globe in it turns into a smudge.  What reads at that size is a
clear shape.

The shape is a phone with the signal leaving it on both sides.  The phone is
what the program is about, and the arcs say "sharing" without a globe -- a
globe at this size is the system's own network icon, which is what the tray
showed before and what was called unrelated to this program.  Four drawings
were put beside the system's panel icons at their real size; the other three
were rejected: phone + globe + cable (the globe and the cable merged at 24px),
a globe with a plug (indistinguishable from the generic network icon), and a
phone beside a laptop (two bare rectangles at 16px).

**Why the drawing carries two colours.**  The theory was that the panel
recolours a ``-symbolic`` icon when it draws it, and that was measured to be
untrue on this desktop: the icon came out in its own colours, dark, on a dark
bar -- invisible.  Relying on the host to repaint it is not something an icon
can do.  So every stroke is drawn twice:

* a light pass (``#bebebe``) underneath,
* a dark pass (``#2e2e2e``) on top.

Both colours are the ones a symbolic icon is allowed to use, so on a host that
*does* recolour them they become the panel's text colour and its attention
colour, and the two-pass structure still reads: one of the two passes always
contrasts with the bar.  On a host that does not recolour -- which is what was
measured here -- the light halo shows on a dark bar and the dark core shows on
a light one.  Either way the icon is visible, with no theme detection, no
second icon file, and nothing to switch at runtime.

Measured on a #2b2b2b bar and a #f2f2f2 bar at 16, 24 and 32px, the ink that
reaches a contrast of 3:1 or better covers 23-33% of the box on both, which is
what a panel icon needs.  ``tools/test_tray_visibility.py`` checks exactly
this, with and without recolouring.

It is written as one SVG in ``scalable/status`` of the hicolor layout, and no
PNG at any size.  Measured:

* the tray library wants the *name* of an icon, not a path to a file.  Given a
  path (which is what 1.0.5 did) the GNOME tray host found nothing and fell
  back to the system's generic globe;
* a theme of our own is not found.  The session's theme (Yaru) inherits from
  hicolor, and a folder handed to the tray as a theme path is not searched
  unless it is the only thing a loader has;
* hicolor has ``scalable/status`` but no ``symbolic/status``, so that is where
  a scalable symbolic icon goes; the name carries the ``-symbolic`` suffix;
* a raster copy at the same name wins the theme lookup at its own size and
  keeps its baked-in colour, which is how 1.0.12 shipped an icon that could
  not follow the theme at all.  There is no PNG any more.

One icon serves both states.  A connected and a disconnected pair was drawn
first, differing by a break in a cable, and the difference was invisible at 16
and 24px; whether the link is up is what the window shows.

    python3 tools/make_tray_icon.py [output-root]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from make_icon import render  # noqa: E402  - shares the Rsvg/GdkPixbuf path

#: Sizes a panel asks a theme for.  16 and 24 are the common heights; 32 and 48
#: are for scaled panels and for the menu, which shows the icon larger.
SIZES = (16, 24, 32, 48)

#: The icon's name, which is also its file name: a theme finds an icon by the
#: name of its file.  The ``-symbolic`` suffix lets a host that does recolour
#: treat it as one, and does no harm on a host that does not.
NAME = "pdanet-tray-symbolic"

#: The two colours a symbolic icon is allowed to use.  A host that recolours
#: replaces the first with the panel's text colour and the second with its
#: attention colour; a host that does not leaves them as they are.  Both are
#: used, in two passes, so the drawing works either way -- see the module
#: docstring and the measurements in tools/test_tray_visibility.py.
FOREGROUND = "#2e2e2e"
HALO = "#bebebe"

#: The mark, in a 24-unit box, so a stroke of 2 units is 2px at 24px and can
#: be reasoned about in pixels.
_PHONE = '<rect x="8.4" y="2.2" width="8.4" height="19.6" rx="2.4"/>'
_ARC_RIGHT = '<path d="M18.6 8.4 A6.6 6.6 0 0 1 18.6 15.6"/>'
_ARC_LEFT = '<path d="M5.4 8.4 A6.6 6.6 0 0 0 5.4 15.6"/>'
_HOME_BAR = '<line x1="10.8" y1="18.6" x2="14.4" y2="18.6"/>'
_SHAPE = _PHONE + _ARC_RIGHT + _ARC_LEFT + _HOME_BAR

#: The drawing: a wide light pass, then a narrower dark pass on top.  The
#: light one is 4.4 units wide and the dark one 2.2, so on a dark bar a 1.1
#: unit light edge shows on either side of the dark core, and on a light bar
#: the dark core itself is the visible line.  Measured, the ink that reaches
#: 3:1 covers 23-33% of the box on both bars at 16, 24 and 32px.
MARK = f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">
  <g class="symbolic" fill="none" stroke="{HALO}" stroke-width="4.4"
     stroke-linecap="round" stroke-linejoin="round">{_SHAPE}</g>
  <g class="symbolic" fill="none" stroke="{FOREGROUND}" stroke-width="2.2"
     stroke-linecap="round" stroke-linejoin="round">{_SHAPE}</g>
</svg>
"""


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parent.parent
    icons = root / "data" / "icons"
    hicolor = icons / "hicolor"

    # The drawing itself: one scalable file in the theme's status directory.
    #
    # **No PNG copies are written, and that is the whole point.**  A symbolic
    # icon is recoloured by the shell at render time: GNOME Shell asks St for
    # the icon *by name*, St resolves the name to a file, and only an SVG can
    # be repainted in the panel's text colour.  A PNG at the same name wins
    # the lookup at its own size -- measured with both present, 22, 24 and
    # 48px resolved to the PNG while 16 and 32 resolved to the SVG -- and a
    # PNG keeps whatever colour was baked into it.  That is why the tray icon
    # was invisible on a dark panel: it was a #2e2e2e drawing on a #2b2b2b
    # bar, a measured contrast of 1.03, and no amount of redrawing could fix
    # it while a PNG was there to be picked first.
    #
    # The system's own symbolic icons are SVG-only for the same reason: of
    # 1934 `*-symbolic.svg` files on this machine, not one has a
    # `*-symbolic.png` beside it.
    scalable = hicolor / "scalable" / "status"
    scalable.mkdir(parents=True, exist_ok=True)
    (scalable / f"{NAME}.svg").write_text(MARK, encoding="utf-8")
    print(f"  {NAME}.svg")

    # Remove the PNGs an earlier version wrote.  Left behind they would win
    # the lookup again and bring the invisible icon back.
    for size in SIZES:
        stale = hicolor / f"{size}x{size}" / "status" / f"{NAME}.png"
        if stale.exists():
            stale.unlink()
            print(f"  removed {stale.relative_to(icons)} (a PNG cannot be recoloured)")
        folder = hicolor / f"{size}x{size}" / "status"
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()

    # The flat copy in data/icons had the same problem: a PNG beside a
    # hicolor/ folder is still found first for some lookups.
    stale = icons / f"{NAME}.png"
    if stale.exists():
        stale.unlink()
        print(f"  removed {stale.relative_to(icons)} (a PNG cannot be recoloured)")

    # The previous drawing, a plain PNG under the old name, must not linger:
    # the theme would keep finding it first.
    for stale in (
        hicolor / "16x16" / "status" / "pdanet-tray.png",
        hicolor / "24x24" / "status" / "pdanet-tray.png",
        hicolor / "32x32" / "status" / "pdanet-tray.png",
        hicolor / "48x48" / "status" / "pdanet-tray.png",
        icons / "pdanet-tray.png",
    ):
        if stale.exists():
            stale.unlink()
            print(f"  removed {stale.relative_to(root)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
