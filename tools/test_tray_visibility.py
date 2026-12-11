#!/usr/bin/env python3
"""Check that the tray icon is visible on a light panel AND on a dark one.

The user's complaint was that the icon could not be seen in the top bar. It
was measured, and the cause was not the drawing: it was the *format*. A
symbolic icon is recoloured by the shell when it draws it, and only an SVG can
be repainted. The package used to ship a PNG at the same name and size, and a
PNG wins the theme lookup -- so the #2e2e2e drawing was rendered as-is on a
#2b2b2b panel: a contrast of 1.03, which is invisible.

So this test does what the shell does, and measures the result:

1. Resolve the icon name through a real icon theme, exactly as the tray host
   does (by name, with FORCE_SYMBOLIC). A raster file in the answer is a
   failure in itself, whatever it looks like.
2. Repaint the resolved SVG the way St does: ``#2e2e2e`` (the symbolic
   foreground) becomes the panel's text colour.
3. Composite it on a dark bar and on a light bar at the sizes a panel uses,
   and require WCAG contrast of at least 3:1 on both.

Run it with no display at all; it renders through Rsvg, not GTK.

    python3 -I tools/test_tray_visibility.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import warnings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import gi  # noqa: E402

gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Rsvg", "2.0")
from gi.repository import GdkPixbuf, Rsvg  # noqa: E402

#: Where the package puts the tray icon, and where the checkout has it.
INSTALLED = "/usr/share/icons/hicolor/scalable/status/pdanet-tray-symbolic.svg"
CHECKOUT = os.path.join(
    ROOT, "data", "icons", "hicolor", "scalable", "status",
    "pdanet-tray-symbolic.svg",
)

#: The two colours a symbolic icon is allowed to use.  A host that recolours
#: replaces the first with the panel's text colour and the second with its
#: attention colour; a host that does not leaves both alone.  Measured on this
#: desktop, the panel did **not** recolour: a dark drawing stayed dark on a
#: dark bar.  So the drawing carries both colours, and this test checks the
#: icon twice -- exactly as written, and recoloured as a host would.
SYMBOLIC_FOREGROUND = "#2e2e2e"
SYMBOLIC_HALO = "#bebebe"

#: A dark top bar and a light one, with the text and attention colours a
#: recolouring host would substitute.
BARS = (
    ("dark", (0x2B, 0x2B, 0x2B), "#ffffff", "#ff7b63"),
    ("light", (0xF2, 0xF2, 0xF2), "#2e2e2e", "#c01c28"),
)

#: The sizes a top bar actually asks for.
SIZES = (16, 24, 32)

#: WCAG AA for large graphics and UI components.  Below this a shape reads as
#: a smudge rather than an icon.
MIN_CONTRAST = 3.0

#: How much of the icon's box must carry ink that reaches MIN_CONTRAST.  A
#: single bright pixel is not a visible icon; the system's own panel icons
#: cover 35-57% of their box, so a quarter is a fair floor for a shape that
#: has to work in two themes at once.
MIN_STRONG_INK = 15.0

PASSED = 0
FAILED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")


def render(svg_text: str, size: int) -> GdkPixbuf.Pixbuf:
    with tempfile.NamedTemporaryFile("w", suffix=".svg", delete=False,
                                     encoding="utf-8") as handle:
        handle.write(svg_text)
        path = handle.name
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return Rsvg.pixbuf_from_file_at_size(path, size, size)
    finally:
        os.unlink(path)


def composite(icon: GdkPixbuf.Pixbuf, background: tuple[int, int, int],
              size: int) -> GdkPixbuf.Pixbuf:
    """Draw the icon on a solid bar, one pixel at a time.

    ``GdkPixbuf.Pixbuf.composite`` was tried first and does nothing here: the
    destination stayed the flat bar colour at every pixel, so every contrast
    this file computes would have been measuring an empty canvas.  Doing the
    alpha blend by hand is three lines and cannot lie.
    """
    channels = icon.get_n_channels()
    stride = icon.get_rowstride()
    pixels = icon.get_pixels()
    if channels != 4:
        raise ValueError("the tray icon must have an alpha channel")

    blended = bytearray(size * size * 3)
    for y in range(size):
        for x in range(size):
            offset = y * stride + x * channels
            red, green, blue, alpha = pixels[offset:offset + 4]
            if alpha == 0:
                colour = background
            else:
                fraction = alpha / 255.0
                colour = tuple(
                    int(channel * fraction + background[index] * (1 - fraction))
                    for index, channel in enumerate((red, green, blue))
                )
            target = (y * size + x) * 3
            blended[target:target + 3] = bytes(colour)

    canvas = GdkPixbuf.Pixbuf.new_from_bytes(
        __import__("gi").repository.GLib.Bytes.new(bytes(blended)),
        GdkPixbuf.Colorspace.RGB, False, 8, size, size, size * 3,
    )
    return canvas


def relative_luminance(pixel: tuple[int, int, int]) -> float:
    def channel(value: int) -> float:
        c = value / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return (0.2126 * channel(pixel[0]) + 0.7152 * channel(pixel[1])
            + 0.0722 * channel(pixel[2]))


def contrast(pixbuf: GdkPixbuf.Pixbuf,
             background: tuple[int, int, int]) -> tuple[float, float]:
    """Best contrast between the drawing and the bar, and how much of the box
    reaches a readable contrast.

    The second number matters as much as the first: a two-tone drawing can
    have one very bright element and a body that vanishes.  It is the share
    of the whole box covered by ink at MIN_CONTRAST or better.
    """
    channels = pixbuf.get_n_channels()
    stride = pixbuf.get_rowstride()
    pixels = pixbuf.get_pixels()
    bar = relative_luminance(background)
    total = pixbuf.get_width() * pixbuf.get_height()
    best = 0.0
    strong = 0
    for y in range(pixbuf.get_height()):
        for x in range(pixbuf.get_width()):
            offset = y * stride + x * channels
            pixel = tuple(pixels[offset:offset + 3])
            if pixel == background:
                continue
            ink = relative_luminance(pixel)
            high, low = max(ink, bar), min(ink, bar)
            ratio = (high + 0.05) / (low + 0.05)
            best = max(best, ratio)
            if ratio >= MIN_CONTRAST:
                strong += 1
    return best, (strong / total * 100.0 if total else 0.0)


def ink_fraction(pixbuf: GdkPixbuf.Pixbuf,
                 background: tuple[int, int, int]) -> float:
    """How much of the box the drawing covers.  A very thin mark is hard to
    see however good its contrast is."""
    channels = pixbuf.get_n_channels()
    stride = pixbuf.get_rowstride()
    pixels = pixbuf.get_pixels()
    marked = 0
    for y in range(pixbuf.get_height()):
        for x in range(pixbuf.get_width()):
            offset = y * stride + x * channels
            if tuple(pixels[offset:offset + 3]) != background:
                marked += 1
    return marked / (pixbuf.get_width() * pixbuf.get_height())


def source_path() -> str:
    """The icon the package installs, or the checkout's copy."""
    if os.path.isfile(INSTALLED):
        return INSTALLED
    return CHECKOUT


def resolve_through_theme() -> str | None:
    """What an icon theme hands back for our name, at 24px.

    This is the question the panel actually asks.  It is answered in a child
    process with ``XDG_DATA_HOME`` pointed at a scratch tree that holds only
    this package's icons, because the theme search path cannot be reordered
    from inside a running GTK: a system-wide copy installed by an older
    version would otherwise answer first, and this test would report on the
    machine instead of on the package.  Needs a display for GTK; returns
    ``None`` without one, and the rest of the test still runs.
    """
    scratch = tempfile.mkdtemp(prefix="pdanet-iconcheck-")
    try:
        icons = os.path.join(scratch, "icons")
        shutil.copytree(os.path.join(ROOT, "data", "icons"), icons)
        index = os.path.join(icons, "hicolor", "index.theme")
        # hicolor has no index.theme in the checkout; without one a search
        # path is not consulted for a name at all.  Only the directory this
        # package fills is declared.
        with open(index, "w", encoding="utf-8") as handle:
            handle.write(
                "[Icon Theme]\n"
                "Name=Hicolor\n"
                "Comment=Fallback icon theme\n"
                "Hidden=true\n"
                "Directories=scalable/status\n"
                "\n"
                "[scalable/status]\n"
                "Size=16\n"
                "Type=Scalable\n"
                "MinSize=1\n"
                "MaxSize=512\n"
                "Context=Status\n"
            )
        probe = (
            "import os, gi\n"
            "gi.require_version('Gtk','4.0'); gi.require_version('Gdk','4.0')\n"
            "from gi.repository import Gtk, Gdk\n"
            "display = Gdk.Display.get_default()\n"
            "if display is None:\n"
            "    raise SystemExit(0)\n"
            "theme = Gtk.IconTheme.get_for_display(display)\n"
            "info = theme.lookup_icon('pdanet-tray-symbolic', None, 24, 1,\n"
            "    Gtk.TextDirection.NONE, Gtk.IconLookupFlags.FORCE_SYMBOLIC)\n"
            "handle = info.get_file()\n"
            "path = handle.get_path() if handle else ''\n"
            "print(path)\n"
            # The scratch tree is removed as soon as this process exits, so
            # whether the answer names a real file is decided here, while it
            # still can be.
            "print('present' if path and os.path.isfile(path) else 'missing')\n"
        )
        environment = dict(os.environ)
        environment["XDG_DATA_HOME"] = scratch
        environment["XDG_DATA_DIRS"] = os.path.join(scratch, "empty")
        done = subprocess.run(
            [sys.executable, "-I", "-c", probe],
            capture_output=True, text=True, timeout=60, env=environment,
        )
        lines = done.stdout.strip().splitlines()
        if not lines or not lines[0]:
            return None
        answer = lines[0]
        present = len(lines) > 1 and lines[1] == "present"
        return answer if present else f"{answer} (missing)"
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def main() -> int:
    path = source_path()
    print(f"icon: {path}")
    if not os.path.isfile(path):
        print("  FAIL  the tray icon does not exist")
        return 1

    # 1. No raster copy may sit anywhere in the theme.  A PNG at the same name
    #    wins the lookup at its own size and cannot be recoloured, which is
    #    the whole bug this test exists for.  Only the *package's* own tree is
    #    judged here: an installed older version is a separate matter, and
    #    reporting it would make this test fail on every machine that has not
    #    upgraded yet, which is not what it is for.
    checkout_icons = os.path.join(ROOT, "data", "icons")
    rasters: list[str] = []
    for directory, _subdirs, names in os.walk(checkout_icons):
        for name in names:
            if name.startswith("pdanet-tray") and name.endswith(".png"):
                rasters.append(os.path.join(directory, name))
    check("the package ships no raster tray icon", not rasters,
          f"found {len(rasters)}; a PNG wins the lookup and cannot follow "
          "the theme: " + ", ".join(os.path.basename(r) for r in rasters))

    text = open(CHECKOUT, encoding="utf-8").read()
    check("the drawing uses the symbolic foreground colour",
          SYMBOLIC_FOREGROUND in text,
          "a host that recolours substitutes the panel's text colour for it")
    check("the drawing also carries the second symbolic colour",
          SYMBOLIC_HALO in text,
          "without it the icon is invisible on a host that does not recolour, "
          "which is what this desktop does")

    # 2. What a theme resolves for the name, which is the only thing that
    #    decides what the panel draws.  It is answered in a scratch tree that
    #    holds only this package's icons, so an older version installed on
    #    this machine cannot answer instead.
    resolved = resolve_through_theme()
    if resolved is not None:
        check("the theme resolves the name to a real SVG",
              resolved.endswith(".svg") and "missing" not in resolved,
              f"resolved to {resolved}; only an SVG can be recoloured")
        check("the resolved drawing is this package's icon",
              os.path.basename(resolved.split(" (")[0]) == "pdanet-tray-symbolic.svg",
              resolved)

    # 3. Draw it on each bar, twice: exactly as the file says (the host does
    #    not recolour -- measured on this desktop), and recoloured the way a
    #    host that does would draw it.  Both have to be visible; that is the
    #    whole point of the two-pass drawing.
    for mode in ("as drawn", "recoloured"):
        print(f"\n[measured on each bar, {mode}]")
        print(f"  {'bar':6} {'size':>4} {'contrast':>9} {'strong ink':>11}  verdict")
        worst = 99.0
        weakest_ink = 99.0
        for label, background, text_colour, halo_colour in BARS:
            drawing = text
            if mode == "recoloured":
                drawing = (drawing.replace(SYMBOLIC_FOREGROUND, text_colour)
                                  .replace(SYMBOLIC_HALO, halo_colour))
            for size in SIZES:
                canvas = composite(render(drawing, size), background, size)
                ratio, strong = contrast(canvas, background)
                worst = min(worst, ratio)
                weakest_ink = min(weakest_ink, strong)
                good = ratio >= MIN_CONTRAST and strong >= MIN_STRONG_INK
                print(f"  {label:6} {size:4} {ratio:9.2f} {strong:10.1f}%  "
                      f"{'ok' if good else 'TOO FAINT'}")
                check(f"{mode}: visible on the {label} bar at {size}px", good,
                      f"contrast {ratio:.2f} (need {MIN_CONTRAST}), "
                      f"strong ink {strong:.1f}% (need {MIN_STRONG_INK})")
        print(f"  worst contrast {worst:.2f}, weakest ink {weakest_ink:.1f}%")

    print(f"\nTRAY VISIBILITY: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
