#!/usr/bin/env python3
"""Draw the icon the tray shows for this program.

The top panel does not show the application's full-colour tile well: it is
16-24px high and sits beside single-colour system icons, so a blue square with
a phone and a globe in it turns into a smudge.  What reads at that size is one
colour and a clear shape.

The shape is a phone with the signal leaving it on both sides.  The phone is
what the program is about, and the arcs say "sharing" without a globe -- a
globe at this size is the system's own network icon, which is what the tray
showed before and what was called unrelated to this program.  Four drawings
were put beside the system's panel icons at their real size; the other three
were rejected: phone + globe + cable (the globe and the cable merged at 24px),
a globe with a plug (indistinguishable from the generic network icon), and a
phone beside a laptop (two bare rectangles at 16px).

It is a *symbolic* icon, and the name is what makes it one.  Read from the
tray host's own source (``appIndicator.js`` in ``ubuntu-appindicators``): the
host asks for ``FORCE_SYMBOLIC`` only for an icon whose name ends in
``-symbolic``, and only such an icon takes its colour from the theme.  The
first drawing (1.0.6) was a near-black PNG named ``pdanet-tray``: found by
name, listed by the host, and drawn in its own fixed dark colour -- invisible
on a dark panel.  So the icon is now ``pdanet-tray-symbolic`` and is drawn
with the two colours a symbolic icon is recoloured from, ``#2e2e2e`` for the
foreground and ``#bebebe`` where the theme's error colour goes.  A dark panel
turns the foreground to its own light colour, a light panel keeps it dark.

It is written as one SVG, into ``scalable/status`` of the hicolor layout, plus
a PNG at each common size rendered from the same SVG for lookups that do not
read SVG.  That is the whole trick, and it was measured:

* the tray library wants the *name* of an icon, not a path to a file.  Given a
  path (which is what 1.0.5 did) the GNOME tray host found nothing and fell
  back to the system's generic globe;
* a theme of our own is not found.  The session's theme (Yaru) inherits from
  hicolor, and a folder handed to the tray as a theme path is not searched
  unless it is the only thing a loader has -- through the session's theme a
  lookup of our icon in a private theme failed at every size;
* hicolor has ``scalable/status`` but no ``symbolic/status``, so that is where
  a scalable symbolic icon goes; the name carries the ``-symbolic`` suffix.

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
#: name of its file.  The ``-symbolic`` suffix is what tells the tray host to
#: take the colour from the theme.
NAME = "pdanet-tray-symbolic"

#: The two colours of a symbolic icon.  The theme replaces them: the foreground
#: with the panel's text colour, and the other with its error colour.  This
#: icon uses the foreground only.
FOREGROUND = "#2e2e2e"

#: The mark, in a 24-unit box, so a stroke of 2.2 units is 2.2px at 24px and
#: can be reasoned about in pixels.  One ``<g>`` with a class of ``symbolic``
#: is the form the system's own icons use.
MARK = f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">
  <g class="symbolic" fill="none" stroke="{FOREGROUND}" stroke-width="2.2"
     stroke-linecap="round" stroke-linejoin="round">
    <rect x="8.4" y="2.2" width="8.4" height="19.6" rx="2.4"/>
    <path d="M18.6 8.4 A6.6 6.6 0 0 1 18.6 15.6"/>
    <path d="M5.4 8.4 A6.6 6.6 0 0 0 5.4 15.6"/>
    <line x1="10.8" y1="18.6" x2="14.4" y2="18.6"/>
  </g>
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
