#!/usr/bin/env python3
"""Hold the tray, the About window and the menus to what was asked for.

What was asked for, in two rounds:

1. The window's own menu has an Exit item, and the tray's right-click menu is
   exactly two items: open the program, and exit.
2. The close button hides the window to the tray.  It was not hiding, because
   the tray library the package depended on never got an icon onto the
   desktop's tray: the library said it was connected and the tray host never
   heard of it.  The icon now lives in a helper process that uses the library
   the host does list.
3. The author's cards left the main window and live in the About window, with
   GitHub added.  The About window has no Details and no Credits page, and the
   window's menu no longer has "Refresh devices" (the Device row has a button
   for that).

Each is easy to undo by accident, so each is checked here.  The static part
reads the source and the package metadata and needs nothing installed.  The
live part runs the real application on a private session bus against a fake
tray host, so the real desktop is never touched; it is skipped, and reported
as skipped, when the tools or the tray bridge are absent.

    python3 -I tools/test_tray_exit.py
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WINDOW = os.path.join(ROOT, "pdanet_linux", "ui", "window.py")
ABOUT = os.path.join(ROOT, "pdanet_linux", "ui", "about.py")
APP = os.path.join(ROOT, "pdanet_linux", "app.py")
TRAY = os.path.join(ROOT, "pdanet_linux", "ui", "tray.py")
HELPER = os.path.join(ROOT, "pdanet_linux", "ui", "tray_helper.py")
PROTOCOL = os.path.join(ROOT, "pdanet_linux", "ui", "tray_protocol.py")
CONTROL = os.path.join(ROOT, "packaging", "control")
BUS_CONFIG = os.path.join(ROOT, "tools", "private-bus.conf")
CASE_SCRIPT = os.path.join(ROOT, "tools", "tray_case.py")

#: The bridge packages the helper needs.  The first is the Python bridge of
#: the library the tray host lists; it pulls in the library itself and GTK3's
#: bridge.
TRAY_PACKAGES = ("gir1.2-ayatanaappindicator3-0.1",)
#: The library that never reached the tray host.  The package must not depend
#: on it any more: it was removed from the archive two days after it was
#: first used.
OLD_TRAY_PACKAGE = "gir1.2-ayatanaappindicatorglib-2.0"

#: The tray menu, in order.  A tray menu is read at a glance, so it is two
#: items and no more.  (label, action the helper reports)
TRAY_MENU = (("Open PdaNet", "open"), ("Exit", "quit"))
#: The window's menu, in order.  Exit is last because it ends the program.
WINDOW_MENU = ["About PdaNet for Linux", "Exit"]
#: The author's cards, in order, as the About window shows them.
AUTHOR_LINKS = (
    ("Telegram", "t.me/tscsam", "https://t.me/tscsam"),
    ("YouTube", "youtube.com/@tscsam", "https://youtube.com/@tscsam"),
    ("GitHub", "github.com/TSCSAM-DEV", "https://github.com/TSCSAM-DEV"),
    ("WebSite", "digitkey.online", "https://digitkey.online"),
)
#: The live cases, and what each stands for.
CASES = (
    ("with-host", "a desktop that has a tray"),
    ("no-host", "a desktop that has no tray"),
    ("tray-exit", "Exit chosen from the tray while the window is hidden"),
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


def button_label(node: ast.expr):
    """The string given as ``label=`` to a ``Gtk.Button(...)``, or ``None``."""
    if not isinstance(node, ast.Call):
        return None
    maker = node.func
    if not (isinstance(maker, ast.Attribute) and maker.attr == "Button"):
        return None
    for keyword in node.keywords:
        if keyword.arg == "label" and isinstance(keyword.value, ast.Constant):
            return keyword.value.value
    return None


def required_versions(tree: ast.Module) -> dict[str, str]:
    """Every namespace a module asks for: ``{namespace: version}``.

    Read from the ``gi.require_version(...)`` calls, so it is what the module
    loads and not what it mentions.
    """
    versions: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "require_version"):
            continue
        args = node.args
        if (len(args) >= 2 and isinstance(args[0], ast.Constant)
                and isinstance(args[1], ast.Constant)):
            versions[str(args[0].value)] = str(args[1].value)
    return versions


def imported_names(tree: ast.Module, module: str) -> set[str]:
    """Names imported ``from <module> import ...``."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith(module):
            names.update(alias.name for alias in node.names)
    return names


# ------------------------------------------------------------------ static


def tray_menu_checks() -> None:
    print("[the tray menu is two items: open, and exit]")
    text = source_of(PROTOCOL)
    tree = ast.parse(text)
    items = module_constant(tree, "MENU_ITEMS")
    check("MENU_ITEMS is a module-level literal", items is not None)
    if items is not None:
        got = tuple(tuple(entry) for entry in items)
        check("the menu is exactly the two requested items, in order",
              got == TRAY_MENU, str(got))
        check("neither item connects or disconnects the link",
              not any("toggle" in action for _, action in got), str(got))
    check("the menu is built from MENU_ITEMS, not written out by hand",
          "MENU_ITEMS" in source_of(HELPER))
    check("the protocol file loads no toolkit, so both sides can import it",
          "require_version" not in text and "gi.repository" not in text)

    print("\n[the icon is made with the library the tray host lists]")
    # Read as code, not as text: both files explain themselves in comments
    # that name the other library, and a text search cannot tell a comment
    # from a call.
    helper_versions = required_versions(ast.parse(source_of(HELPER)))
    check("the helper uses AyatanaAppIndicator3",
          helper_versions.get("AyatanaAppIndicator3") == "0.1", str(helper_versions))
    check("the helper does not use the library that never reached the host",
          "AyatanaAppIndicatorGlib" not in helper_versions)
    check("the helper runs on GTK3", helper_versions.get("Gtk") == "3.0")
    tray_versions = required_versions(ast.parse(source_of(TRAY)))
    check("the application's side never loads GTK3 or the tray library",
          "Gtk" not in tray_versions and "AyatanaAppIndicator3" not in tray_versions,
          str(tray_versions))
    tray_imports = imported_names(ast.parse(source_of(TRAY)), "tray_helper")
    check("the application's side does not import the helper file", not tray_imports,
          f"it imports {sorted(tray_imports)}; importing the helper would load "
          "GTK3 into the GTK4 process")
    shared = imported_names(ast.parse(source_of(TRAY)), "tray_protocol")
    check("the application's side reads the shared names from the protocol file",
          {"INTERFACE", "OBJECT_PATH", "bus_name_for"} <= shared, str(sorted(shared)))
    helper_shared = imported_names(ast.parse(source_of(HELPER)), "tray_protocol")
    check("the helper reads the same file", {"INTERFACE", "OBJECT_PATH"} <= helper_shared,
          str(sorted(helper_shared)))

    print("\n[nothing half-removed is left behind]")
    both = source_of(TRAY) + source_of(APP)
    check("the removed tray-toggle action is gone", "tray-toggle" not in both)
    check("the old 'Connect / Disconnect' tray label is gone",
          "Connect / Disconnect" not in both)
    # The argument as an argument, not as part of a longer name: the
    # application keeps _on_connect_action, which is the Ctrl+Enter shortcut
    # and has nothing to do with the tray.
    constructor = method(ast.parse(source_of(TRAY)), "__init__")
    arguments = [a.arg for a in constructor.args.args] if constructor else []
    check("TrayIcon takes no on_connect argument", "on_connect" not in arguments, str(arguments))
    check("TrayIcon takes a show callback and a quit callback",
          "on_show" in arguments and "on_quit" in arguments, str(arguments))


def tray_icon_checks() -> None:
    print("\n[the tray is given the icon's name, not a path]")
    text = source_of(HELPER)
    tree = ast.parse(text)
    icon = module_constant(ast.parse(source_of(PROTOCOL)), "TRAY_ICON")
    check("TRAY_ICON is defined in the shared file", bool(icon), str(icon))
    # The suffix is the whole difference between an icon that follows the
    # theme and one that does not.  Read from the tray host's own source: it
    # asks for a symbolic lookup only under a name ending in -symbolic.  The
    # 1.0.6 icon was named without it and was drawn in its one baked colour,
    # near-black, which a dark panel made invisible.
    check("the icon's name ends in -symbolic, so the panel takes its colour from the theme",
          bool(icon) and icon.endswith("-symbolic"), str(icon))
    check("the helper reads TRAY_ICON from it", "TRAY_ICON" in imported_names(tree, "tray_protocol"))
    check("the helper never hands the tray a theme folder of its own",
          "new_with_path" not in text,
          "a folder of our own was tried and the host never looked inside it")
    check("the helper asks the theme whether the icon is there", "has_icon" in text)
    # The reason it is a name: measured on the desktop, a path made the host
    # fall back to the generic globe.
    # The application's side passes the helper the icon *folder* to fall back
    # on, never a file to show.
    launch = ast.parse(source_of(TRAY))
    passed = [
        node for node in ast.walk(launch)
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
        and node.value.attr == "Popen"
    ]
    check("the application's side passes the helper no icon file",
          "_icon_dir" in source_of(TRAY) and "_icon_path" not in source_of(TRAY),
          "it should pass the folder the helper may fall back on")
    status = os.path.join(ROOT, "data", "icons", "hicolor")
    scalable = os.path.join(status, "scalable", "status", f"{icon}.svg")
    check("the icon is one scalable SVG in the theme's status directory",
          bool(icon) and os.path.isfile(scalable), scalable)
    if os.path.isfile(scalable):
        with open(scalable, encoding="utf-8") as handle:
            drawing = handle.read()
        # The drawing must carry both symbolic colours: one for a host that
        # recolours it, and a second so it is still visible on a host that
        # does not -- measured, this desktop's panel does not, and a
        # single-colour icon was invisible on a dark bar.
        check("the drawing carries the symbolic foreground colour",
              "#2e2e2e" in drawing)
        check("the drawing also carries the second symbolic colour",
              "#bebebe" in drawing,
              "without it the icon vanishes on a panel that does not recolour")
        check("the drawing is not a fixed-colour picture like the 1.0.6 one",
              "stroke=\"#2e2e2e\"" in drawing)
    # The tray icon is one SVG and nothing else.  A raster copy at the same
    # name wins the theme lookup at its own size and keeps its baked-in
    # colour, which is exactly why the icon was invisible on a dark panel
    # (measured: contrast 1.03).  The system's own symbolic icons are
    # SVG-only for the same reason.
    for size in (16, 24, 32, 48):
        path = os.path.join(status, f"{size}x{size}", "status", f"{icon}.png")
        check(f"there is no {size}px raster tray icon", not os.path.isfile(path),
              f"{path} would win the lookup and cannot follow the theme")
    check("no private icon theme is left over", not os.path.isdir(os.path.join(ROOT, "data", "icons", "tray")))
    check("the old, non-symbolic icon is gone",
          not os.path.isfile(os.path.join(ROOT, "data", "icons", "pdanet-tray.png")),
          "a theme finds it first and it does not follow the theme")


def helper_launch_checks() -> None:
    print("\n[the helper is started so that it can run]")
    tray = source_of(TRAY)
    # Measured: under -I a child cannot import its package unless the package
    # root is put on the path in code.  A file path, -m and PYTHONPATH all
    # failed with ModuleNotFoundError.
    check("the helper is started with the package root on its path",
          "sys.path.insert(0, sys.argv.pop(1))" in tray)
    check("the helper's error output is kept, not dropped",
          "stderr=self._helper_error" in tray and "DEVNULL,\n" not in tray.split("Popen")[1][:600],
          "a helper that dies in silence is how the tray was lost once already")
    check("the helper reports its presence, and is asked rather than assumed",
          '"State"' in tray and "ReportState" in tray)
    check("a State signal is subscribed by the helper's bus name",
          "signal_subscribe" in tray and "self._bus_name" in tray)


def close_button_checks() -> None:
    print("\n[the close button hides to the tray only when an icon is there]")
    tree = ast.parse(source_of(APP))
    handler = method(tree, "_on_close_request")
    check("_on_close_request exists", handler is not None)
    if handler is not None:
        dumps = ast.dump(handler)
        check("it returns True, which keeps the window from being destroyed",
              "Constant(value=True)" in dumps)
        check("it hides the window", "set_visible" in dumps)
        check("it asks the tray, and lets the window close otherwise",
              "available" in dumps and "Constant(value=False)" in dumps)
        check("it does nothing once the program is quitting", "_quitting" in dumps)
        returns = [n for n in ast.walk(handler) if isinstance(n, ast.Return)]
        check("it has no unreachable tail", len(returns) <= 2, f"{len(returns)} returns")

    check("a hidden window comes back when the icon goes away",
          method(tree, "_on_tray_presence_changed") is not None
          and "on_presence_changed" in source_of(APP))

    tray_tree = ast.parse(source_of(TRAY))
    available = method(tray_tree, "available")
    check("TrayIcon.available exists", available is not None)
    if available is not None:
        dumps = ast.dump(available)
        check("it is the helper's report, read each time it is asked",
              "_up" in dumps and "True" in dumps)


def window_menu_checks() -> None:
    print("\n[the window's own menu]")
    tree = ast.parse(source_of(WINDOW))
    builder = method(tree, "_build_ui")
    check("_build_ui exists", builder is not None)
    if builder is not None:
        labels = [
            label for label in (button_label(node) for node in ast.walk(builder))
            if label is not None
        ]
        check("the menu's buttons, in order", labels == WINDOW_MENU, str(labels))
        check("Refresh devices is gone from the menu",
              "Refresh devices" not in source_of(WINDOW))
        check("the Device row still has its refresh button",
              "view-refresh-symbolic" in source_of(WINDOW))

    handler = method(tree, "_on_exit_clicked")
    check("_on_exit_clicked exists", handler is not None)
    if handler is not None:
        dumps = ast.dump(handler)
        check("Exit activates the application's quit action",
              "activate_action" in dumps and "quit" in dumps)
        check("the menu is closed before the program exits", "popdown" in dumps)
        check("Exit takes the widget GTK passes", len(handler.args.args) >= 2,
              "GTK passes the button to every 'clicked' handler")

    app_tree = ast.parse(source_of(APP))
    quits = [
        node for node in ast.walk(app_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "new"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "SimpleAction"
        and node.args and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "quit"
    ]
    check("the application defines the 'quit' action the item uses", bool(quits))


def about_window_checks() -> None:
    print("\n[the About window: the author's cards, and no Details or Credits]")
    window = source_of(WINDOW)
    check("the Developer group is gone from the main window",
          "_build_author_section" not in window and "Developer" not in window)
    check("the main window no longer opens links itself",
          "_open_uri" not in window and "AUTHOR_LINKS" not in window)

    text = source_of(ABOUT)
    tree = ast.parse(text)
    links = module_constant(tree, "AUTHOR_LINKS")
    check("AUTHOR_LINKS is a module-level literal in about.py", links is not None)
    if links is not None:
        got = tuple((title, subtitle, uri) for title, subtitle, uri, *_ in links)
        check("the four cards, in order, GitHub included", got == AUTHOR_LINKS, str(got))
        check("every URI is https", all(u.startswith("https://") for _, _, u in got))
        icons_dir = os.path.join(ROOT, "data", "icons")
        for entry in links:
            artwork = entry[3] if len(entry) > 3 else ""
            path = os.path.join(icons_dir, artwork) if artwork else ""
            check(f"the card '{entry[0]}' has its avatar: {artwork}",
                  bool(path) and os.path.isfile(path))

    check("the About window is built by hand, not from Adw.AboutWindow",
          "Adw.AboutWindow(" not in text and "Adw.AboutDialog(" not in text,
          "the ready-made window always has eight pages and cannot lose any")
    check("it is a single page with nothing to navigate to",
          "NavigationPage" not in text and "NavigationView" not in text)
    check("it never adds a credit section", "add_credit_section" not in text)
    check("the menu item opens the About window of our own",
          "AboutWindow(parent=self)" in window and "about_window.present()" in window)

    show = method(ast.parse(window), "_show_about")
    if show is not None:
        dumps = ast.dump(show)
        check("no card is focused when the window opens",
              "set_focus" in dumps and "None" in dumps)
        check("the window is built once and shown again, not rebuilt",
              window.count("AboutWindow(parent=self)") == 1)


def package_checks() -> None:
    print("\n[the package depends on the bridge the helper needs]")
    text = source_of(CONTROL)

    def field(name: str) -> str:
        match = re.search(rf"^{name}:\s*((?:.*\n(?:[ \t].*\n)*))", text, re.M)
        return match.group(1) if match else ""

    depends = field("Depends")
    for package in TRAY_PACKAGES:
        check(f"{package} is in Depends", package in depends)
    check(f"{OLD_TRAY_PACKAGE} is nowhere in the package's metadata",
          OLD_TRAY_PACKAGE not in text,
          "it was removed from the archive; depending on it makes the package uninstallable")

    version = package_version()
    deb = os.path.join(ROOT, "dist", f"pdanet-linux_{version}_amd64.deb")
    if not version or not os.path.isfile(deb):
        skip("the built .deb declares the dependency", "dist/ has no package for this version")
        return
    info = subprocess.run(["dpkg-deb", "-f", deb, "Depends"],
                          capture_output=True, text=True).stdout
    for package in TRAY_PACKAGES:
        check(f"the built .deb depends on {package}", package in info)
    check("the built .deb does not depend on the library that was removed",
          OLD_TRAY_PACKAGE not in info)
    files = subprocess.run(["dpkg-deb", "-c", deb], capture_output=True, text=True).stdout
    check("the built .deb ships the helper and the shared protocol file",
          "tray_helper.py" in files and "tray_protocol.py" in files)
    check("the built .deb ships the About window", "ui/about.py" in files)
    check("the built .deb ships the GitHub avatar", "link-github.png" in files)
    check("the built .deb installs the scalable symbolic drawing",
          "./usr/share/icons/hicolor/scalable/status/pdanet-tray-symbolic.svg" in files)
    # A symbolic icon is recoloured by the shell, and only an SVG can be.  A
    # raster copy at the same name wins the theme lookup at its own size and
    # keeps its baked colour -- measured on a dark panel, #2e2e2e on #2b2b2b
    # is a contrast of 1.03, i.e. invisible.  So the package ships none.
    check("the built .deb carries no raster tray icon",
          "pdanet-tray-symbolic.png" not in files,
          "a PNG cannot follow the theme, and it wins the lookup")
    check("the built .deb no longer carries the non-symbolic icon",
          "status/pdanet-tray.png" not in files,
          "it would be found first, and it does not follow the theme")


def package_version() -> str:
    path = os.path.join(ROOT, "pdanet_linux", "__init__.py")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', source_of(path))
    return match.group(1) if match else ""


# -------------------------------------------------------------------- live


def tray_bridge_importable() -> bool:
    """Can a child process load the tray bridge?  Asked of a child, because
    loading it here would bring GTK3 into this process."""
    probe = (
        "import gi; gi.require_version('Gtk', '3.0'); "
        "gi.require_version('AyatanaAppIndicator3', '0.1'); "
        "import gi.repository.AyatanaAppIndicator3"
    )
    try:
        done = subprocess.run([sys.executable, "-I", "-c", probe],
                              capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def live_checks() -> None:
    print("\n[the real application, on a private session bus]")
    missing = [tool for tool in ("dbus-run-session", "xvfb-run") if not shutil.which(tool)]
    if missing:
        skip("run the application", "not installed: " + ", ".join(missing))
        return
    if not tray_bridge_importable():
        skip("run the application",
             f"the tray bridge {TRAY_PACKAGES[0]} is not installed here")
        return

    # The helper takes a bus name derived from the real application id.  That
    # is safe only on a bus this run owns, which is what dbus-run-session
    # gives; on the real session the name belongs to the user's running copy.
    # The real application, run three times below, must not write into the
    # home it is started with unless the report is asked for.  The live cases
    # get a home of their own in run_case(); this checks that it stays empty.
    leftovers = []
    for case, meaning in CASES:
        print(f"\n  --- {case}: {meaning} ---")
        returncode, output = run_case(case)
        verdict = next((line.strip() for line in output.splitlines()
                        if line.strip().startswith("RESULT:")), "(no RESULT line)")
        check(f"{case}: every step passed",
              returncode == 0 and verdict == "RESULT: ALL PASS",
              f"exit {returncode}, {verdict}")
        for line in output.splitlines():
            if line.strip().startswith(("FAIL", "TIMEOUT")):
                print(f"        {line.strip()}")


def run_case(case: str):
    """Run one case of ``tray_case.py`` inside its own bus and virtual display."""
    env = {k: v for k, v in os.environ.items() if k != "WAYLAND_DISPLAY"}
    env["GDK_BACKEND"] = "x11"
    # GTK otherwise asks the session bus for the accessibility service, which
    # this private bus cannot start; the warning is noise, the setting is not.
    env["GTK_A11Y"] = "none"
    # A home of this run's own.  The real application writes its connection
    # report and its tunnel log under the home directory, and a private bus or
    # a virtual display does not change that.  Left alone, a live case wrote
    # its report into the user's real home -- measured: a connect.log appeared
    # there, labelled "diagnostic build", while the user's own copy was 1.0.5.
    with tempfile.TemporaryDirectory(prefix="pdanet-tray-home-") as home:
        env["HOME"] = home
        env.pop("PDANET_REPORT", None)     # the report is not asked for here
        command = [
            "dbus-run-session", f"--config-file={BUS_CONFIG}", "--",
            "xvfb-run", "-a", "-s", "-screen 0 900x900x24",
            sys.executable, "-I", "-B", CASE_SCRIPT, case, ROOT,
        ]
        try:
            done = subprocess.run(command, capture_output=True, text=True,
                                  timeout=90, env=env)
        except subprocess.TimeoutExpired:
            return 124, "TIMEOUT"
        wrote_report = (Path(home) / ".cache" / "pdanet-linux" / "connect.log").exists()
    if wrote_report:
        # The case failed, whether or not its own checks passed: a program that
        # writes into the home it was given without being asked is wrong.
        done.stderr += "\nFAIL  the application wrote a connection report into its home unasked"
        return 1, done.stdout + done.stderr
    return done.returncode, done.stdout + done.stderr


def main() -> int:
    tray_menu_checks()
    tray_icon_checks()
    helper_launch_checks()
    close_button_checks()
    window_menu_checks()
    about_window_checks()
    package_checks()
    live_checks()

    print(f"\nTRAY EXIT: {PASSED} passed, {FAILED} failed"
          + (f", {SKIPPED} skipped" if SKIPPED else ""))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
