#!/usr/bin/env python3
"""Draw the PdaNet application icon and render it at every needed size.

The icon is a phone connected by a cable to a globe -- the shortest honest
drawing of what the program does.  It is authored in SVG (so it stays sharp at
any size, and can be re-rendered by anyone) and rasterised here with librsvg,
which is already a dependency of any GTK4 desktop.

There are two drawings, not one scaled down:

* ``DETAILED`` is used from 48px up, where the meridians of the globe and the
  phone's speaker slit still resolve.
* ``SIMPLE`` is used below that.  At 16 and 32 pixels the globe's three
  latitude lines collapse into a grey smudge and the screen becomes a blob, so
  the small variant keeps only what survives: the tile, a solid phone, a solid
  globe, and a thick cable.  Scaling one drawing to every size is how icons end
  up unrecognisable in the panel.

Design rules, so a later edit does not undo them:

* Everything sits inside a 512x512 canvas with a 48px margin, because GNOME and
  KDE both crop app icons slightly when drawing them in a shell.
* The background is a rounded square, not a circle: circular icons disappear
  into circular launchers.
* The tile is mid blue so white glyphs stay legible on a light *and* a dark
  desktop.
* No text.  An icon that needs a letterform to be understood is a poor icon,
  and letterforms vanish at 16px.

Usage:
    python3 tools/make_icon.py [output-root]

Writes:
    data/icons/app.svg                  the detailed source
    data/icons/app.png                  256x256, used by the window and tray
    data/icons/hicolor/<n>x<n>/apps/io.github.pdanet_linux.png
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: Sizes a desktop actually looks for.  16 and 24 are the panel, 32/48 the
#: window list, 128/256 the application grid, 512 the store page.
SIZES = (16, 24, 32, 48, 64, 128, 256, 512)

#: Below this, the simplified drawing is used.
DETAIL_FLOOR = 48


def _document(body: str) -> str:
    """Wrap ``body`` in the shared canvas, palette, and tile."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512"
     viewBox="0 0 512 512">

  <defs>
    <linearGradient id="tile" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#2b7cd3"/>
      <stop offset="1" stop-color="#15528f"/>
    </linearGradient>
    <linearGradient id="screen" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#dcefff"/>
      <stop offset="1" stop-color="#9dc9f5"/>
    </linearGradient>
    <filter id="soft" x="-30%" y="-30%" width="160%" height="160%">
      <feDropShadow dx="0" dy="8" stdDeviation="10" flood-color="#06213c"
                    flood-opacity="0.35"/>
    </filter>
  </defs>

  <rect x="48" y="48" width="416" height="416" rx="104" fill="url(#tile)"/>
  <rect x="53" y="53" width="406" height="406" rx="99" fill="none"
        stroke="#7fb4ee" stroke-opacity="0.45" stroke-width="3"/>

{body}
</svg>
"""


#: The full drawing.  The cable is a single cubic that leaves the phone's base,
#: dips to about y=410, and meets the globe's lower right; 410 + half the
#: stroke stays clear of the tile's bottom edge at 464.
DETAILED = _document("""  <!-- The globe: the network being borrowed. -->
  <g filter="url(#soft)">
    <circle cx="190" cy="302" r="90" fill="#ffffff"/>
    <g stroke="#15528f" stroke-width="12" fill="none" stroke-linecap="round">
      <line x1="100" y1="302" x2="280" y2="302"/>
      <path d="M112 256 Q190 240 268 256"/>
      <path d="M112 348 Q190 364 268 348"/>
      <ellipse cx="190" cy="302" rx="38" ry="90"/>
      <ellipse cx="190" cy="302" rx="69" ry="90"/>
    </g>
  </g>

  <!-- The phone: where the connection comes from. -->
  <g filter="url(#soft)">
    <rect x="292" y="104" width="136" height="256" rx="26" fill="#0d2a47"/>
    <rect x="292" y="104" width="136" height="256" rx="26" fill="none"
          stroke="#68a8e8" stroke-width="6" stroke-opacity="0.55"/>
    <rect x="304" y="138" width="112" height="178" rx="12"
          fill="url(#screen)"/>
    <rect x="340" y="116" width="40" height="7" rx="3.5" fill="#4b7ba8"/>
    <circle cx="360" cy="336" r="11" fill="#4b7ba8"/>
  </g>

  <!-- The cable, drawn last so it passes in front of both.  It starts at the
       phone's lower edge (360, 356), hangs down to y=420, and comes back up to
       touch the globe at its lower right (262, 336).  Both ends land on a
       shape, which is what makes it read as a cable rather than a loop. -->
  <path d="M360 356 C360 424 320 430 290 416 C268 406 258 378 262 336"
        fill="none" stroke="#f6b73c" stroke-width="24" stroke-linecap="round"/>
  <path d="M360 356 C360 424 320 430 290 416 C268 406 258 378 262 336"
        fill="none" stroke="#ffd98a" stroke-width="7" stroke-linecap="round"
        stroke-opacity="0.7" transform="translate(0,-7)"/>""")


#: The drawing for 16-32px.  Every element is bigger and there is one line on
#: the globe instead of five; the cable is thicker so it survives resampling.
SIMPLE = _document("""  <circle cx="176" cy="306" r="104" fill="#ffffff"/>
  <g stroke="#15528f" stroke-width="20" fill="none" stroke-linecap="round">
    <line x1="72" y1="306" x2="280" y2="306"/>
    <ellipse cx="176" cy="306" rx="52" ry="104"/>
  </g>

  <rect x="272" y="84" width="168" height="292" rx="36" fill="#0d2a47"/>
  <rect x="288" y="124" width="136" height="196" rx="16" fill="url(#screen)"/>

  <path d="M356 372 C356 434 300 438 244 402 C226 390 220 370 226 350"
        fill="none" stroke="#f6b73c" stroke-width="34" stroke-linecap="round"/>""")


def render(svg_text: str, size: int, destination: Path) -> None:
    """Rasterise ``svg_text`` to a square PNG of ``size`` pixels.

    ``Rsvg.pixbuf_from_file_at_size`` is used rather than the cairo API: the
    latter needs pycairo to be visible to GObject-Introspection, which is not
    the case on a stock Ubuntu install (the ``Context`` foreign type is
    unregistered and rendering raises ``KeyError``).  GdkPixbuf is already
    pulled in by GTK, so this path always works.
    """
    import tempfile
    import warnings

    import gi

    gi.require_version("Rsvg", "2.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf, Rsvg  # noqa: F401 - GdkPixbuf registers the format

    with tempfile.NamedTemporaryFile("w", suffix=".svg", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(svg_text)
        source = handle.name
    try:
        with warnings.catch_warnings():
            # librsvg deprecates the pixbuf helpers in favour of the cairo API
            # that does not work here; the warning is noise in a build script.
            warnings.simplefilter("ignore", DeprecationWarning)
            pixbuf = Rsvg.pixbuf_from_file_at_size(source, size, size)
    finally:
        os.unlink(source)

    destination.parent.mkdir(parents=True, exist_ok=True)
    pixbuf.savev(str(destination), "png", [], [])


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve() if len(argv) > 1 else ROOT
    icons = root / "data" / "icons"
    icons.mkdir(parents=True, exist_ok=True)

    source = icons / "app.svg"
    source.write_text(DETAILED, encoding="utf-8")
    print(f"source   {source}")

    # The window and tray use one file; 256 is the size GNOME documents for a
    # hicolor app icon and is large enough to be downscaled by anything.
    render(DETAILED, 256, icons / "app.png")
    print(f"window   {icons / 'app.png'}")

    for size in SIZES:
        artwork = DETAILED if size >= DETAIL_FLOOR else SIMPLE
        target = (
            icons / "hicolor" / f"{size}x{size}" / "apps"
            / "io.github.pdanet_linux.png"
        )
        render(artwork, size, target)
        print(f"hicolor  {target}  ({'detailed' if size >= DETAIL_FLOOR else 'simple'})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
