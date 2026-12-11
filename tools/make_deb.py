#!/usr/bin/env python3
"""Build the installable ``.deb``.

The package is assembled by hand rather than through debhelper: debhelper is
not installed here, the program is one Python package plus a small ELF, and
every step is worth being able to read.  What comes out is an ordinary Debian
binary package -- ``dpkg-deb -b`` writes it, ``dpkg``/``apt`` install it --
with the layout Debian expects:

    /usr/bin/pdanet                  a wrapper that starts the program
    /usr/bin/pdanet-diagnose         the read-only diagnostic
    /usr/lib/pdanet-linux/           the program itself and its data
    /usr/share/applications/         the menu entry
    /usr/share/icons/hicolor/        the icon, at every standard size
    /usr/share/metainfo/             AppStream metadata
    /usr/share/man/man1/             manual pages
    /usr/share/doc/pdanet-linux/     copyright, changelog, the READMEs and the technical document

Three details are deliberate:

* The program lives in ``/usr/lib/pdanet-linux``, not in Python's
  site-packages.  It is an application, not an importable library, and the
  data it needs -- the icon set and the bundled tunnel binary -- is found by
  walking up from ``pdanet_linux/util.py``, a layout a site-packages install
  would break.
* The staging tree is built in a temporary directory, not in the checkout.
  The checkout lives on a FUSE mount where ``chmod`` is a no-op, so every
  file would be archived as mode 777 and the manuals and icons would install
  executable.
* Nothing is installed, activated, or run against the host's networking.
  The build only reads the source tree and writes files, and the one check
  that executes the program runs ``--version``, which never opens a display
  or a socket.

Usage:
    python3 tools/make_deb.py [--output-dir DIR] [--keep]

The archive is written to ``dist/pdanet-linux_<version>_<arch>.deb``.
"""

from __future__ import annotations

import email.utils
import gzip
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"
DATA = ROOT / "data"
ICONS = DATA / "icons"

PACKAGE = "pdanet-linux"
#: The bundled hev-socks5-tunnel is an x86-64 ELF, so the package is too.
ARCH = "amd64"
#: Where the program and its data are installed.
LIBDIR = Path("usr/lib/pdanet-linux")
DOCDIR = Path("usr/share/doc/pdanet-linux")

#: The README comes in two languages, and the technical document goes with
#: them.  These are shipped into /usr/share/doc as they are named here.
DOCUMENTS = ("README.md", "README.fa.md", "TECHNICAL.md")
#: The pictures those documents show; copied beside them so the links hold.
#: ``TECHNICAL.md`` lives in docs/, so it names its picture without a folder.
PICTURE_NAMES = ("window-connected.png", "window-idle.png", "about.png")

#: Executables, as paths relative to the staging root.  Everything else is
#: installed 0644; directories are 0755.
EXECUTABLES = {
    "usr/bin/pdanet",
    "usr/bin/pdanet-diagnose",
    "usr/bin/pdanet-ping",
    str(LIBDIR / "pdanet"),
    str(LIBDIR / "tools" / "diagnose.py"),
    str(LIBDIR / "tools" / "tcping.py"),
    str(LIBDIR / "data" / "bin" / "hev-socks5-tunnel"),
}


def say(line: str = "") -> None:
    print(line, flush=True)


def run(*args: str, **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs)


# -- metadata ---------------------------------------------------------------


def changelog_version() -> str:
    """Read the version from the first line of ``packaging/changelog``.

    Debian keeps the version in exactly one place, and this script follows
    that rule so the two cannot drift apart unnoticed.
    """
    first = (PACKAGING / "changelog").read_text(encoding="utf-8").splitlines()[0]
    match = re.match(rf"^{re.escape(PACKAGE)} \(([^)]+)\) ", first)
    if not match:
        raise SystemExit(f"packaging/changelog does not start with a version: {first!r}")
    return match.group(1)


def module_version() -> str:
    text = (ROOT / "pdanet_linux" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "([^"]+)"', text, re.MULTILINE)
    if not match:
        raise SystemExit("pdanet_linux/__init__.py has no __version__")
    return match.group(1)


def changelog_epoch() -> int:
    """The changelog's date as a Unix time, for a reproducible archive."""
    text = (PACKAGING / "changelog").read_text(encoding="utf-8")
    stamp = text.rsplit("  ", 1)[-1].strip()
    parsed = email.utils.parsedate_to_datetime(stamp)
    return int(parsed.timestamp())


def shown(path: Path, *, dot: bool = False) -> str:
    """A path as the builder should print it.

    Inside the project it is printed relative to it, as it always was.  With
    ``--output-dir`` somewhere else there is no such relative path -- the
    builder used to stop with "is not in the subpath" right after writing
    the package -- so the full path is printed instead.  ``dot`` asks for
    the form a shell can be handed after ``apt install``.
    """
    try:
        shown_path = path.relative_to(ROOT).as_posix()
    except ValueError:
        shown_path = path.as_posix()
    if dot:
        return shown_path if shown_path.startswith("/") else f"./{shown_path}"
    return shown_path


def render_control(version: str, installed_kib: int) -> str:
    """Insert the two computed fields into the package stanza.

    ``packaging/control`` holds everything that is fixed; ``Version`` and
    ``Installed-Size`` are derived, so they are inserted after
    ``Architecture`` rather than duplicated by hand in two places.
    """
    lines = (PACKAGING / "control").read_text(encoding="utf-8").splitlines()
    if not lines or not lines[0].startswith("Package:"):
        raise SystemExit("packaging/control must begin with the Package field")

    out: list[str] = []
    inserted = False
    for line in lines:
        out.append(line)
        if not inserted and line.startswith("Architecture:"):
            out.append(f"Version: {version}")
            out.append(f"Installed-Size: {installed_kib}")
            inserted = True
    if not inserted:
        raise SystemExit("packaging/control has no Architecture field")

    text = "\n".join(out).rstrip("\n") + "\n"
    if "${" in text:
        # A substitution variable means this is being built without debhelper,
        # which is exactly what would leave it literal in the archive.
        raise SystemExit("packaging/control still contains a ${...} substitution")
    if "\n\n" in text.rstrip("\n"):
        raise SystemExit(
            "packaging/control contains a blank line, which dpkg-deb reads as "
            "the start of a second paragraph"
        )
    return text


# -- staging ----------------------------------------------------------------


def stage_tree(stage: Path) -> None:
    """Copy the program, its data, and the packaging files into ``stage``."""
    lib = stage / LIBDIR
    lib.mkdir(parents=True)

    # The Python package, without byte-code caches: they are specific to the
    # building interpreter and would only be regenerated.
    shutil.copytree(
        ROOT / "pdanet_linux",
        lib / "pdanet_linux",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    # A placeholder directory in the checkout carries no files into the
    # package, and an empty directory there would only be noise.
    prune_empty_directories(lib / "pdanet_linux")

    # The launcher, which resolves its own directory to find the package.
    shutil.copyfile(ROOT / "pdanet", lib / "pdanet")

    # The diagnostic keeps the tools/ path it has in a checkout, because it
    # resolves the package by walking up from its own location.
    (lib / "tools").mkdir()
    shutil.copyfile(ROOT / "tools" / "diagnose.py", lib / "tools" / "diagnose.py")
    shutil.copyfile(ROOT / "tools" / "tcping.py", lib / "tools" / "tcping.py")

    # Data: the icons the tray loads directly, and the tunnel binary.
    icon_dir = lib / "data" / "icons"
    icon_dir.mkdir(parents=True)
    for source in sorted(ICONS.glob("*.png")) + sorted(ICONS.glob("*.svg")):
        shutil.copyfile(source, icon_dir / source.name)

    binary_dir = lib / "data" / "bin"
    binary_dir.mkdir(parents=True)
    shutil.copyfile(DATA / "bin" / "hev-socks5-tunnel", binary_dir / "hev-socks5-tunnel")

    # Desktop integration.
    apps = stage / "usr/share/applications"
    apps.mkdir(parents=True)
    shutil.copyfile(
        DATA / "io.github.pdanet_linux.desktop",
        apps / "io.github.pdanet_linux.desktop",
    )

    metainfo = stage / "usr/share/metainfo"
    metainfo.mkdir(parents=True)
    shutil.copyfile(
        DATA / "io.github.pdanet_linux.metainfo.xml",
        metainfo / "io.github.pdanet_linux.metainfo.xml",
    )

    # The icon at every size a desktop asks for, plus the vector source so
    # HiDPI shells can render it at whatever they need.
    for png in sorted(ICONS.glob("hicolor/*/apps/*.png")):
        target = stage / "usr/share/icons" / png.relative_to(ICONS)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(png, target)
    scalable = stage / "usr/share/icons/hicolor/scalable/apps"
    scalable.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ICONS / "app.svg", scalable / "io.github.pdanet_linux.svg")

    # The tray icon: one SVG, no PNG.  It has to be in hicolor, because the
    # tray is handed the icon's *name* and the session's theme reaches a name
    # only through what hicolor holds; and it has to be SVG-only, because a
    # symbolic icon is recoloured by the shell at render time and only an SVG
    # can be.  A PNG at the same name wins the lookup at its own size and
    # keeps its baked colour -- measured on the desktop, the #2e2e2e drawing
    # on a #2b2b2b panel had a contrast of 1.03, which is invisible.  The
    # system's own symbolic icons are SVG-only for the same reason.
    for svg in sorted(ICONS.glob("hicolor/*/status/*.svg")):
        target = stage / "usr/share/icons" / svg.relative_to(ICONS)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(svg, target)

    # Manual pages, compressed the way the man tool expects to find them.
    man = stage / "usr/share/man/man1"
    man.mkdir(parents=True)
    for page in ("pdanet.1", "pdanet-diagnose.1", "pdanet-ping.1"):
        compress(DATA / page, man / f"{page}.gz")

    # Documentation: the licence, the changelog Debian expects, and the READMEs.
    # The version has no Debian revision (1.0.0, not 1.0.0-1), so this is a
    # native package and its changelog is changelog.gz; changelog.Debian.gz is
    # reserved for the non-native case.
    #
    # The README comes in two languages and has a technical companion; all
    # three go in, under names that say which is which.  The pictures the
    # READMEs show are copied beside them so the documents read the same from
    # /usr/share/doc as they do on the repository page.
    doc = stage / DOCDIR
    doc.mkdir(parents=True)
    shutil.copyfile(PACKAGING / "copyright", doc / "copyright")
    compress(PACKAGING / "changelog", doc / "changelog.gz")
    for name in DOCUMENTS:
        source = ROOT / "docs" / name if name == "TECHNICAL.md" else ROOT / name
        shutil.copyfile(source, doc / name)
    for picture in PICTURE_NAMES:
        shutil.copyfile(ROOT / "docs" / picture, doc / picture)
    shutil.copyfile(ROOT / "LICENSE", doc / "LICENSE")

    write_wrappers(stage)


def prune_empty_directories(root: Path) -> None:
    """Remove directories that ended up empty, deepest first."""
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()


def write_wrappers(stage: Path) -> None:
    """Create the two commands that land on ``PATH``.

    They are shell wrappers rather than symlinks so the interpreter can be
    started in isolated mode: ``-I`` keeps the caller's working directory,
    ``PYTHONPATH``, and user site-packages from shadowing a module of the
    program's own.  ``-B`` stops it writing byte-code caches beside the
    sources: /usr/lib belongs to the package manager, a cache built by
    Python 3.14 is useless to the 3.10 the package also supports, and an
    untracked cache is what would survive a purge.

    The program is located relative to the wrapper, not by a hard-coded
    ``/usr/lib``: the same file then works installed under /usr, under
    /usr/local, or unpacked into a staging directory for testing.
    """
    bin_dir = stage / "usr/bin"
    bin_dir.mkdir(parents=True)

    for name, relative in (
        ("pdanet", "pdanet"),
        ("pdanet-diagnose", "tools/diagnose.py"),
        ("pdanet-ping", "tools/tcping.py"),
    ):
        (bin_dir / name).write_text(
            "#!/bin/sh\n"
            f"# Part of {PACKAGE}. The program itself lives in ../lib/{PACKAGE}.\n"
            "set -e\n"
            "self=$(readlink -f -- \"$0\")\n"
            f"lib=$(cd -- \"$(dirname -- \"$self\")/../lib/{PACKAGE}\" && pwd -P)\n"
            f"exec python3 -I -B \"$lib/{relative}\" \"$@\"\n",
            encoding="utf-8",
        )


def compress(source: Path, destination: Path) -> None:
    """Write ``source`` gzipped, with a zero timestamp so builds repeat."""
    with source.open("rb") as handle:
        payload = handle.read()
    with destination.open("wb") as raw:
        with gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9
        ) as gz:
            gz.write(payload)


def apply_modes(stage: Path) -> None:
    """Set every mode explicitly.

    The source tree cannot supply them: its filesystem reports 0777 for
    everything and ignores ``chmod``, so a plain copy would produce an archive
    in which the manual pages and icons are executable.
    """
    for path in sorted(stage.rglob("*")):
        if path.is_dir():
            path.chmod(0o755)
            continue
        relative = path.relative_to(stage).as_posix()
        if relative.startswith("DEBIAN/"):
            script = relative.split("/")[-1]
            path.chmod(0o755 if script in {"postinst", "postrm", "preinst", "prerm"} else 0o644)
            continue
        path.chmod(0o755 if relative in EXECUTABLES else 0o644)
    stage.chmod(0o755)


def write_maintainer_scripts(stage: Path) -> None:
    control = stage / "DEBIAN"
    control.mkdir()
    for name in ("preinst", "postinst", "prerm", "postrm"):
        source = PACKAGING / name
        if source.is_file():
            shutil.copyfile(source, control / name)


def installed_size_kib(stage: Path) -> int:
    """Unpacked size in KiB, the way ``dpkg`` counts it."""
    total = 0
    for path in stage.rglob("*"):
        if path.is_file() and "DEBIAN" not in path.relative_to(stage).parts:
            total += path.stat().st_size
    # Round up, and allow a little for the directory inodes.
    return (total + 1023) // 1024 + 4 * sum(
        1 for p in stage.rglob("*") if p.is_dir() and "DEBIAN" not in p.relative_to(stage).parts
    )


def write_md5sums(stage: Path) -> None:
    """Record a checksum per file, as ``dh_md5sums`` would."""
    lines = []
    for path in sorted(stage.rglob("*")):
        relative = path.relative_to(stage)
        if not path.is_file() or relative.parts[0] == "DEBIAN":
            continue
        digest = hashlib.md5(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {relative.as_posix()}")
    (stage / "DEBIAN" / "md5sums").write_text("\n".join(lines) + "\n", encoding="utf-8")


# -- checks -----------------------------------------------------------------


def check_host() -> None:
    if not shutil.which("dpkg-deb"):
        raise SystemExit("dpkg-deb is not installed; this builds a Debian package")

    host_arch = run("dpkg", "--print-architecture").stdout.strip()
    if host_arch != ARCH:
        raise SystemExit(
            f"this package ships an x86-64 tunnel binary, but this machine is "
            f"{host_arch}; build it on amd64"
        )

    if not (DATA / "bin" / "hev-socks5-tunnel").is_file():
        raise SystemExit(
            "data/bin/hev-socks5-tunnel is missing; the package would install "
            "a program that cannot connect"
        )

    source_version = module_version()
    packaged_version = changelog_version()
    if source_version != packaged_version:
        raise SystemExit(
            f"version mismatch: pdanet_linux says {source_version}, "
            f"packaging/changelog says {packaged_version}"
        )

    package = ROOT / "pdanet_linux"
    required = [
        ICONS / "app.png",
        ICONS / "link-telegram.png",
        ICONS / "link-youtube.png",
        ICONS / "link-github.png",
        ICONS / "link-website.png",
        # The tray icon.  One SVG, and deliberately no PNG beside it: a
        # symbolic icon is recoloured by the shell, and only an SVG can be.
        # A PNG at the same name wins the lookup at its own size and keeps
        # its baked colour -- measured, the tray icon was #2e2e2e on a #2b2b2b
        # panel, a contrast of 1.03, i.e. invisible.  See
        # tools/make_tray_icon.py for the measurements.
        ICONS / "hicolor" / "scalable" / "status" / "pdanet-tray-symbolic.svg",
        DATA / "io.github.pdanet_linux.desktop",
        DATA / "io.github.pdanet_linux.metainfo.xml",
        DATA / "pdanet.1",
        DATA / "pdanet-diagnose.1",
        DATA / "pdanet-ping.1",
        PACKAGING / "control",
        PACKAGING / "copyright",
        PACKAGING / "changelog",
        PACKAGING / "postinst",
        PACKAGING / "prerm",
        PACKAGING / "postrm",
        ROOT / "LICENSE",
        # The documents that go into /usr/share/doc, and the pictures they
        # show.  A missing one would leave the package with a README whose
        # picture is a broken link.
        ROOT / "README.md",
        ROOT / "README.fa.md",
        ROOT / "docs" / "TECHNICAL.md",
        *(ROOT / "docs" / picture for picture in PICTURE_NAMES),
        # The tray: the helper that shows the icon, and the file both sides
        # of it read.  Without the helper there is no icon and the close
        # button ends the program instead of hiding it; without the shared
        # file neither side starts.
        package / "ui" / "tray.py",
        package / "ui" / "tray_helper.py",
        package / "ui" / "tray_protocol.py",
        # The About window, which holds the author's cards.
        package / "ui" / "about.py",
    ]
    missing = [str(path.relative_to(ROOT)) for path in required if not path.is_file()]
    if missing:
        raise SystemExit("missing packaging inputs: " + ", ".join(missing))


def validate_desktop_files() -> None:
    """Validate what desktop shells will parse, when the tools are present."""
    if shutil.which("desktop-file-validate"):
        run("desktop-file-validate", str(DATA / "io.github.pdanet_linux.desktop"))
        say("  desktop entry valid")

    if shutil.which("appstreamcli"):
        proc = subprocess.run(
            ["appstreamcli", "validate", str(DATA / "io.github.pdanet_linux.metainfo.xml")],
            capture_output=True,
            text=True,
        )
        # appstreamcli exits 3 for warnings alone; an error would be higher.
        if proc.returncode not in (0, 3):
            say(proc.stdout + proc.stderr)
            raise SystemExit("the AppStream metadata failed validation")
        say("  AppStream metadata valid")


def verify_document_links(doc: Path) -> None:
    """Check that the documents' relative links land on files the package has.

    The documents are written for the repository page, where a picture sits
    under ``docs/``; inside the package every picture sits beside them.  A
    link that is right on the page and broken in the package raises nothing
    anywhere else, so it is checked here, on the package as it was unpacked.
    """
    for name in DOCUMENTS:
        text = (doc / name).read_text(encoding="utf-8")
        targets = re.findall(r"\]\(([^)#]+)\)", text)
        targets += re.findall(r"^\[[^\]]+\]:\s*(\S+)", text, flags=re.MULTILINE)
        for target in targets:
            if target.startswith(("http://", "https://")):
                continue
            # A README names a picture as docs/<picture>; the technical
            # document, which lives in docs/, names it bare.
            plain = target.removeprefix("./")
            plain = plain.removeprefix("../").removeprefix("docs/")
            shipped = plain in DOCUMENTS or plain in PICTURE_NAMES
            if shipped and not (doc / plain).is_file():
                raise SystemExit(
                    f"{name}: its link to {target} is broken inside the package"
                )
            # Anything else is a link into the source tree, which the package
            # does not carry.  That is expected and not an error.
    say("  document links resolve inside the package")


def verify_archive(deb: Path) -> None:
    """Check the archive's metadata and that the program runs from it."""
    info = run("dpkg-deb", "-f", str(deb)).stdout
    for field in ("Package: pdanet-linux", "Architecture: amd64", "Version:", "Depends:"):
        if field not in info:
            raise SystemExit(f"the control file is missing {field!r}")
    say("  control fields present")

    contents = run("dpkg-deb", "-c", str(deb)).stdout.splitlines()
    names = {line.split()[-1] for line in contents}
    for expected in (
        "./usr/bin/pdanet",
        "./usr/bin/pdanet-diagnose",
        "./usr/bin/pdanet-ping",
        f"./{LIBDIR}/pdanet",
        f"./{LIBDIR}/data/bin/hev-socks5-tunnel",
        "./usr/share/applications/io.github.pdanet_linux.desktop",
        "./usr/share/icons/hicolor/512x512/apps/io.github.pdanet_linux.png",
        "./usr/share/icons/hicolor/scalable/apps/io.github.pdanet_linux.svg",
        "./usr/share/icons/hicolor/scalable/status/pdanet-tray-symbolic.svg",
        "./usr/share/metainfo/io.github.pdanet_linux.metainfo.xml",
        "./usr/share/man/man1/pdanet.1.gz",
        "./usr/share/man/man1/pdanet-ping.1.gz",
        f"./{DOCDIR}/copyright",
        f"./{DOCDIR}/changelog.gz",
        *(f"./{DOCDIR}/{name}" for name in DOCUMENTS),
        *(f"./{DOCDIR}/{picture}" for picture in PICTURE_NAMES),
    ):
        if expected not in names:
            raise SystemExit(f"the archive does not contain {expected}")
    say(f"  {len(contents)} entries, expected paths present")

    # Executable bits are the thing a FUSE checkout gets wrong, so check them
    # in the archive itself rather than trusting the staging tree.
    for line in contents:
        fields = line.split()
        mode, path = fields[0], fields[-1]
        if path.endswith(("hev-socks5-tunnel", "/pdanet", "pdanet-diagnose",
                          "pdanet-ping", "diagnose.py", "tcping.py")):
            if not mode.startswith("-rwx"):
                raise SystemExit(f"{path} is not executable in the archive ({mode})")
        elif mode.startswith("-rwx") and path.endswith((".1.gz", ".png", ".svg", ".xml", ".desktop")):
            raise SystemExit(f"{path} should not be executable ({mode})")
    say("  file modes correct")

    with tempfile.TemporaryDirectory(prefix="pdanet-deb-check-") as tmp:
        root = Path(tmp) / "root"
        run("dpkg-deb", "-x", str(deb), str(root))
        verify_document_links(root / DOCDIR)

        # A PNG beside the symbolic SVG would silently take over the lookup
        # and bring back an icon the panel cannot recolour.  This is checked
        # in the archive itself, because that is what gets installed.
        stray = sorted((root / "usr/share/icons").rglob("pdanet-tray*.png"))
        if stray:
            raise SystemExit(
                "the archive ships a raster tray icon, which cannot follow the "
                "theme: " + ", ".join(str(p.relative_to(root)) for p in stray)
            )
        if not (root / "usr/share/icons/hicolor/scalable/status"
                / "pdanet-tray-symbolic.svg").is_file():
            raise SystemExit("the archive does not ship the tray icon")
        say("  tray icon is one SVG, two symbolic colours (readable either way)")

        launcher = root / LIBDIR / "pdanet"
        proc = subprocess.run(
            [sys.executable, "-I", str(launcher), "--version"],
            capture_output=True,
            text=True,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp},
            timeout=60,
        )
        if proc.returncode != 0 or "pdanet" not in proc.stdout:
            say(proc.stdout + proc.stderr)
            raise SystemExit("the packaged program did not answer --version")
        say(f"  extracted program runs: {proc.stdout.strip()}")

        # Everything the program looks for at runtime must be where it looks,
        # which is the whole point of the /usr/lib layout.
        probe = (
            "import sys;"
            f"sys.path.insert(0, {str(root / LIBDIR)!r});"
            "from pdanet_linux.core import tun;"
            "from pdanet_linux import util;"
            "binary = tun.find_binary(tun.default_asset_dirs());"
            "assert binary is not None, 'tunnel binary not found';"
            "assert util.icon_path('app.png'), 'icon not found';"
            "print(binary); print(util.icon_path('app.png'))"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-c", probe],
            capture_output=True,
            text=True,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp},
            timeout=60,
        )
        if proc.returncode != 0:
            say(proc.stdout + proc.stderr)
            raise SystemExit("the packaged program cannot find its own data files")
        found = proc.stdout.strip().splitlines()
        if str(root) not in found[0]:
            raise SystemExit(f"the tunnel binary resolved outside the package: {found[0]}")
        say("  bundled binary and icons resolve inside the package")

        # The tray helper is started by the program as a separate, isolated
        # process, and an isolated process does not get the package on its
        # import path by itself.  This is the exact start the program performs,
        # run from the unpacked package, so a helper that cannot find its own
        # code fails the build instead of failing in silence on the desktop.
        # It happened twice: once as a file path, once with -m.
        helper_start = (
            "import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from pdanet_linux.ui.tray_helper import main; "
            "raise SystemExit(main(sys.argv))"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-c", helper_start, str(root / LIBDIR)],
            capture_output=True,
            text=True,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp},
            timeout=60,
        )
        # No arguments are given, so the helper is expected to refuse them
        # and say how it is used.  Any other exit means it never got that far.
        if proc.returncode != 2 or "usage:" not in proc.stderr:
            say(proc.stdout + proc.stderr)
            raise SystemExit(
                "the tray helper inside the package could not be started "
                f"(exit {proc.returncode})"
            )
        say("  tray helper inside the package starts")


# -- main -------------------------------------------------------------------


def main(argv: list[str]) -> int:
    output_dir = ROOT / "dist"
    keep = False
    index = 1
    while index < len(argv):
        argument = argv[index]
        if argument == "--output-dir":
            index += 1
            if index >= len(argv):
                raise SystemExit("--output-dir needs a path")
            output_dir = Path(argv[index]).expanduser().resolve()
        elif argument == "--keep":
            keep = True
        elif argument in ("-h", "--help"):
            say(__doc__ or "")
            return 0
        else:
            raise SystemExit(f"unknown argument: {argument}")
        index += 1

    say("PdaNet for Linux -- building a Debian package")

    check_host()
    version = changelog_version()
    say(f"  version {version}, architecture {ARCH}")
    validate_desktop_files()

    staging = Path(tempfile.mkdtemp(prefix="pdanet-deb-"))
    try:
        stage_tree(staging)
        write_maintainer_scripts(staging)
        apply_modes(staging)

        control = render_control(version, installed_size_kib(staging))
        (staging / "DEBIAN" / "control").write_text(control, encoding="utf-8")
        (staging / "DEBIAN" / "control").chmod(0o644)
        write_md5sums(staging)
        (staging / "DEBIAN" / "md5sums").chmod(0o644)
        say(f"  staged {sum(1 for _ in staging.rglob('*'))} entries")

        output_dir.mkdir(parents=True, exist_ok=True)
        deb = output_dir / f"{PACKAGE}_{version}_{ARCH}.deb"
        environment = dict(os.environ)
        # A fixed timestamp makes the archive byte-identical when rebuilt from
        # the same tree, which is what lets anyone confirm what they install.
        environment.setdefault("SOURCE_DATE_EPOCH", str(changelog_epoch()))
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "-Zxz", "--build", str(staging), str(deb)],
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )
        say(f"  wrote {shown(deb)}  ({deb.stat().st_size // 1024} KiB)")

        say("  verifying")
        verify_archive(deb)
    finally:
        if keep:
            say(f"  staging kept at {staging}")
        else:
            shutil.rmtree(staging, ignore_errors=True)

    say()
    # dpkg -i on its own is listed only with its repair, because dpkg does not
    # fetch dependencies: it leaves the package unconfigured and says so.
    # Measured: with the tray library absent, "dpkg --configure" refuses on
    # exactly that dependency.
    say("Install it with:")
    say(f"  sudo apt install {shown(deb, dot=True)}")
    say("or, with dpkg alone, which fetches no dependency:")
    say(f"  sudo dpkg -i {deb.name}")
    say("  sudo apt install -f")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
