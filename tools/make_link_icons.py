#!/usr/bin/env python3
"""Draw the circular avatars shown beside the author's links.

Each row in the "Developer" group carries a 40px avatar.  Three identical
chain-link glyphs -- which is what a placeholder icon theme offers -- would
leave the rows distinguishable only by reading them, so each avatar carries
its destination's own colour and mark instead: Telegram's plane on Telegram
blue, YouTube's play button on YouTube red, and a globe on the same blue the
application tile uses, so the website row reads as "this program's author"
rather than as a fourth unrelated brand.

The drawings are kept here as SVG text rather than as checked-in artwork so
the result is reproducible: run this script and the PNGs are written again,
byte for byte.  Sizes are 128px so a 40px avatar stays sharp on a 2x display
and still has room if the row grows.

Usage:
    python3 tools/make_link_icons.py [output-root]

Writes:
    data/icons/link-telegram.png
    data/icons/link-youtube.png
    data/icons/link-website.png
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from make_icon import render  # noqa: E402  - shares the Rsvg/GdkPixbuf path

#: Rendered at 128px; the window asks for 40.  Scaling down is what keeps the
#: circle's edge smooth on a HiDPI screen, while 40.5px + antialiasing does not.
SIZE = 128

#: The worker's Telegram plane, which is a circle with the plane cut out.  It
#: is filled with ``fill-rule="evenodd"`` over a white disc, so the cut-out
#: shows white: a white plane on a blue circle, which is the real mark.  Using
#: the path as-is (no white disc) would punch a transparent plane instead, and
#: the row's own background would show through it.
_TELEGRAM_PATH = (
    "M11.944 0A12 12 0 0 0 0 12a12 12 0 0 0 12 12 12 12 0 0 0 12-12A12 12 0 0 "
    "0 12 0a12 12 0 0 0-.056 0zm4.962 7.224c.1-.002.321.023.465.14a.506.506 "
    "0 0 1 .171.325c.016.093.036.306.02.472-.18 1.898-.962 6.502-1.36 8.627-"
    ".168.9-.499 1.201-.82 1.23-.696.065-1.225-.46-1.9-.902-1.056-.693-1.653"
    "-1.124-2.678-1.8-1.185-.78-.417-1.21.258-1.91.177-.184 3.247-2.977 "
    "3.307-3.23.007-.032.014-.15-.056-.212s-.174-.041-.249-.024c-.106.024-"
    "1.793 1.14-5.061 3.345-.48.33-.913.49-1.302.48-.428-.008-1.252-.241-"
    "1.865-.44-.752-.245-1.349-.374-1.297-.789.027-.216.325-.437.893-.663 "
    "3.498-1.524 5.83-2.529 6.998-3.014 3.332-1.386 4.025-1.627 4.476-1.635z"
)

TELEGRAM = f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128"
     viewBox="0 0 128 128">
  <defs>
    <linearGradient id="brand" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#3db2e6"/>
      <stop offset="1" stop-color="#1b8fbf"/>
    </linearGradient>
  </defs>
  <!-- The white disc is only the plane's fill; the blue circle drawn over it
       has exactly the same radius, so no white shows anywhere else. -->
  <circle cx="64" cy="64" r="63" fill="#ffffff"/>
  <path fill="url(#brand)" fill-rule="evenodd" transform="scale(5.25)"
        d="{_TELEGRAM_PATH}"/>
</svg>
"""

#: YouTube's mark is a rounded rectangle with a play triangle punched out of
#: it.  Here the pair is inverted -- a white rectangle on a red disc -- because
#: a red rectangle on a red circle would dissolve into one shape.  The
#: rectangle is 74x46 inside the 128 canvas, the proportion the real mark uses.
YOUTUBE = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128"
     viewBox="0 0 128 128">
  <defs>
    <linearGradient id="brand" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#ff3b30"/>
      <stop offset="1" stop-color="#d0021b"/>
    </linearGradient>
  </defs>
  <circle cx="64" cy="64" r="63" fill="url(#brand)"/>
  <rect x="27" y="41" width="74" height="46" rx="15" fill="#ffffff"/>
  <path d="M56 52.5 L 78 64 L 56 75.5 Z" fill="#d0021b"/>
</svg>
"""

#: The website has no brand of its own, so it borrows the application tile's
#: blue and draws the plainest possible globe: an outline, one meridian, and
#: the equator.  Filled shapes were tried first and turn into a dark smudge at
#: 40px, which is the same reason the application icon drops detail below 48.
WEBSITE = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128"
     viewBox="0 0 128 128">
  <defs>
    <linearGradient id="brand" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#2b7cd3"/>
      <stop offset="1" stop-color="#15528f"/>
    </linearGradient>
  </defs>
  <circle cx="64" cy="64" r="63" fill="url(#brand)"/>
  <g fill="none" stroke="#ffffff" stroke-width="7" stroke-linecap="round">
    <circle cx="64" cy="64" r="29"/>
    <line x1="35" y1="64" x2="93" y2="64"/>
    <ellipse cx="64" cy="64" rx="14" ry="29"/>
  </g>
</svg>
"""

#: GitHub's octocat mark.  It is one closed path, drawn white on the near-black
#: disc GitHub uses for its own avatar, so the card reads as GitHub before the
#: label is read.  The mark is wider than it is tall, so it is centred by hand
#: inside the 128px canvas rather than scaled to fill it.
_GITHUB_PATH = (
    "M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 "
    "0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13"
    "-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66"
    ".07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15"
    "-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27"
    "c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 "
    "0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 "
    "0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"
)

GITHUB = f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128"
     viewBox="0 0 128 128">
  <defs>
    <linearGradient id="brand" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#24292f"/>
      <stop offset="1" stop-color="#0d1117"/>
    </linearGradient>
  </defs>
  <circle cx="64" cy="64" r="63" fill="url(#brand)"/>
  <g transform="translate(30 28) scale(4.25)">
    <path fill="#ffffff" fill-rule="evenodd" d="{_GITHUB_PATH}"/>
  </g>
</svg>
"""

DRAWINGS = (
    ("link-telegram.png", TELEGRAM),
    ("link-youtube.png", YOUTUBE),
    ("link-website.png", WEBSITE),
    ("link-github.png", GITHUB),
)


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parent.parent
    icons = root / "data" / "icons"
    icons.mkdir(parents=True, exist_ok=True)

    for name, drawing in DRAWINGS:
        target = icons / name
        render(drawing, SIZE, target)
        print(f"avatar   {target}  ({SIZE}x{SIZE}, {target.stat().st_size} bytes)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
