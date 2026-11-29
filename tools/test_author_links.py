#!/usr/bin/env python3
"""Hold the author's links and the pdanet.co rule to what was asked for.

Three things were requested and each is easy to undo by accident later:

1. The author's details are *in the program*, in the About window: a Developer
   group with Telegram, YouTube, GitHub, and the website.  They used to be on
   the main window; they were moved into the About window, which was rebuilt
   by hand so that it has no Details and no Credits page around them.
2. ``pdanet.co`` is *not* in the program.  It belongs to the companion Android
   app, which is a different product; the program must not send anyone there.
3. The requirement for that companion app is stated in the *release
   description* -- the AppStream metadata, the package description, and the
   README -- which is read before installing rather than from inside the
   running program.

So the checks are split the same way: the program's own files must be free of
``pdanet.co``, and the packaging and documentation must mention it.

The About window is built for real when a display is available, because the
failure this guards against -- a row that looks like a link but is not
activatable -- cannot be seen in the source.  Without a display the live part
is skipped and the static checks still run.

    xvfb-run -a python3 -I tools/test_author_links.py
"""

from __future__ import annotations

import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ABOUT = os.path.join(ROOT, "pdanet_linux", "ui", "about.py")
WINDOW = os.path.join(ROOT, "pdanet_linux", "ui", "window.py")
PACKAGE = os.path.join(ROOT, "pdanet_linux")
ICONS = os.path.join(ROOT, "data", "icons")

#: The author's cards, in the order the About window shows them.
EXPECTED = (
    ("Telegram", "t.me/tscsam", "https://t.me/tscsam"),
    ("YouTube", "youtube.com/@tscsam", "https://youtube.com/@tscsam"),
    ("GitHub", "github.com/TSCSAM-DEV", "https://github.com/TSCSAM-DEV"),
    ("WebSite", "digitkey.online", "https://digitkey.online"),
)

PASSED = 0
FAILED = 0
SKIPPED = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")


def skip(name: str, why: str) -> None:
    global SKIPPED
    SKIPPED += 1
    print(f"  SKIP  {name} — {why}")


def source_of(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def module_constant(tree: ast.Module, name: str):
    """The literal value assigned to a module-level ``NAME``, or ``None``."""
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    return None


def method(tree: ast.AST, name: str):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    return None


def string_constants(path: str) -> list[str]:
    """Every string literal in a Python file, for a textual sweep."""
    tree = ast.parse(source_of(path))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def files_under(directory: str, suffix: str) -> list[str]:
    found = []
    for base, _dirs, names in os.walk(directory):
        for name in names:
            if name.endswith(suffix):
                found.append(os.path.join(base, name))
    return sorted(found)


def static_checks() -> None:
    print("[the four cards, in order, each with its own avatar]")
    tree = ast.parse(source_of(ABOUT))
    links = module_constant(tree, "AUTHOR_LINKS")
    check("AUTHOR_LINKS is a module-level literal in about.py", links is not None)
    if links is None:
        return
    got = tuple((title, subtitle, uri) for title, subtitle, uri, *_ in links)
    check("four cards", len(got) == 4, str(len(got)))
    for (title, subtitle, uri), expected in zip(got, EXPECTED):
        check(f"{expected[0]} points at {expected[1]}",
              (title, subtitle, uri) == expected, f"got {(title, subtitle, uri)}")
    check("every URI is https", all(uri.startswith("https://") for _, _, uri, *_ in links),
          str([uri for _, _, uri, *_ in links]))

    artwork_names = []
    for entry in links:
        artwork = entry[3] if len(entry) > 3 else ""
        artwork_names.append(artwork)
        path = os.path.join(ICONS, artwork) if artwork else ""
        check(f"{artwork or '(none)'} exists", bool(path) and os.path.isfile(path), path)
    check("the four avatars are four different files",
          len(set(artwork_names)) == len(artwork_names), str(sorted(artwork_names)))

    print("\n[the About window wires the rows to the browser]")
    builder = method(tree, "_build_links")
    check("_build_links exists", builder is not None)
    if builder is not None:
        dumps = ast.dump(builder)
        check("a row is activated, not merely clicked", "'activated'" in dumps)
        check("rows are marked activatable", "set_activatable" in dumps)
        check("activation calls _open_uri", "_open_uri" in dumps)
    check("_open_uri exists", method(tree, "_open_uri") is not None)

    print("\n[the cards are in the About window and nowhere else]")
    window = source_of(WINDOW)
    check("the main window does not build them",
          "_build_author_section" not in window and "AUTHOR_LINKS" not in window)
    check("the main window does not open links",
          "_open_uri" not in window and "UriLauncher" not in window)
    check("the menu item opens the About window of our own",
          "from .about import AboutWindow" in window
          and "AboutWindow(parent=self)" in window)


def pdanet_co_checks() -> None:
    print("\n[pdanet.co is not in the program]")
    offenders: list[str] = []
    for path in files_under(PACKAGE, ".py") + files_under(PACKAGE, ".css"):
        text = source_of(path)
        if "pdanet.co" in text:
            offenders.append(os.path.relpath(path, ROOT))
    check("no source file in pdanet_linux/ names pdanet.co",
          not offenders, ", ".join(offenders))

    about_strings = string_constants(ABOUT)
    check("no string in about.py contains pdanet.co",
          not any("pdanet.co" in text for text in about_strings))

    print("\n[the author is credited instead]")
    author = module_constant(ast.parse(source_of(ABOUT)), "AUTHOR")
    check("AUTHOR is set", bool(author), str(author))
    check("the placeholder 'contributors' is gone",
          "contributors" not in source_of(ABOUT).lower())
    show = method(ast.parse(source_of(WINDOW)), "_show_about")
    check("_show_about exists", show is not None)
    if show is not None:
        # The call the ready-made window would be: Adw.AboutWindow(...).
        ready_made = [
            node for node in ast.walk(show)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("AboutWindow", "AboutDialog")
        ]
        check("About is not the ready-made eight-page window", not ready_made,
              "it should open the window of our own")
        check("the imported AboutWindow is ours, from about.py",
              "from .about import AboutWindow" in source_of(WINDOW))

    print("\n[the release description names the companion app]")
    for relative, label in (
        ("data/io.github.pdanet_linux.metainfo.xml", "AppStream metadata"),
        ("packaging/control", "package description"),
        ("README.md", "README"),
    ):
        text = source_of(os.path.join(ROOT, relative))
        check(f"the {label} says pdanet.co is where the companion app comes from",
              "pdanet.co" in text)
        check(f"the {label} calls it a separate product",
              re.search(r"separate product|not part of this package", text) is not None,
              "no sentence distinguishing the two")

    metainfo = source_of(os.path.join(ROOT, "data/io.github.pdanet_linux.metainfo.xml"))
    check("the AppStream homepage is the author's site",
          "<url type=\"homepage\">https://digitkey.online</url>" in metainfo)
    check("the AppStream developer is the author",
          "<name>tscsam</name>" in metainfo)

    control = source_of(os.path.join(ROOT, "packaging/control"))
    check("the package Homepage is the author's site",
          "Homepage: https://digitkey.online" in control)


def live_checks() -> None:
    print("\n[the About window as built, when a display is available]")
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        gi.require_version("GLib", "2.0")
        from gi.repository import Adw, GLib, Gtk  # noqa: F401
    except (ImportError, ValueError) as exc:
        skip("build the window", f"GTK not importable: {exc}")
        return

    if not Gtk.init_check():
        skip("build the window", "no display; run under xvfb-run")
        return

    sys.path.insert(0, ROOT)
    from pdanet_linux.ui.about import AUTHOR, AUTHOR_LINKS, AboutWindow  # noqa: E402

    application = Adw.Application(application_id="io.github.pdanet_linux.author_test")
    holder: dict[str, object] = {}

    def build() -> None:
        # An application ends as soon as it has no window of its own, and the
        # About window belongs to its parent.  The parent is created for the
        # application and never shown.
        parent = Adw.ApplicationWindow(application=application)
        window = AboutWindow(parent=parent)
        holder["window"] = window
        window.present()
        GLib.timeout_add(700, done)
        return None

    def done() -> bool:
        application.quit()
        return False

    application.connect("activate", lambda _app: build())
    GLib.timeout_add_seconds(20, lambda: application.quit() or False)
    application.run([])

    window = holder.get("window")
    check("the window was built", window is not None)
    if window is None:
        return

    # It is one page: nothing in it leads anywhere else.
    pages = []

    def walk(widget) -> None:
        if isinstance(widget, Adw.NavigationPage):
            pages.append(widget.get_title())
        child = widget.get_first_child()
        while child is not None:
            walk(child)
            child = child.get_next_sibling()

    walk(window)
    check("it has no pages to navigate to", not pages, str(pages))
    groups = []

    def groups_of(widget) -> None:
        if isinstance(widget, Adw.PreferencesGroup):
            groups.append(widget.get_title())
        child = widget.get_first_child()
        while child is not None:
            groups_of(child)
            child = child.get_next_sibling()

    groups_of(window)
    check("its one group is Developer", [g for g in groups if g] == ["Developer"], str(groups))

    rows = window.link_rows
    check("four rows", len(rows) == 4, str(len(rows)))
    for row, (title, subtitle, _uri) in zip(rows, EXPECTED):
        check(f"row '{title}' has that title and subtitle",
              row.get_title() == title and row.get_subtitle() == subtitle,
              f"{row.get_title()!r} / {row.get_subtitle()!r}")
        check(f"row '{title}' is activatable", row.get_activatable())
    check("the order matches the request",
          [row.get_title() for row in rows] == [title for title, _, _ in EXPECTED],
          str([row.get_title() for row in rows]))
    check("every row carries an avatar", all(row.get_first_child() is not None for row in rows))
    check("the description credits the author",
          AUTHOR in (rows[0].get_ancestor(Adw.PreferencesGroup).get_description() or "")
          if rows else False)

    # Activation must reach the browser, not the terminal.  Gtk.UriLauncher is
    # replaced for the duration of this check; a real launch would open a
    # browser window in the middle of a test run.
    opened: list[str] = []
    original = Gtk.UriLauncher.new

    def fake_new(uri=None):
        opened.append(uri)
        return original("https://example.invalid/")

    Gtk.UriLauncher.new = staticmethod(fake_new)
    try:
        for row in rows:
            row.emit("activated")
    finally:
        Gtk.UriLauncher.new = original
    check("activating each row asked for its own URL",
          opened == [uri for _, _, uri in EXPECTED], str(opened))


def main() -> int:
    static_checks()
    pdanet_co_checks()
    live_checks()

    print(f"\nAUTHOR LINKS: {PASSED} passed, {FAILED} failed"
          + (f", {SKIPPED} skipped" if SKIPPED else ""))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
