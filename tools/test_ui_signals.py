#!/usr/bin/env python3
"""Catch signal handlers whose signature GTK will not call.

GTK passes the emitting widget as the last argument to every signal handler.
A bound method declared as ``def handler(self) -> None`` therefore raises
``TypeError: takes 1 positional argument but 2 were given`` the moment the
widget is clicked -- and because the traceback goes to the terminal rather
than the window, the button just appears to do nothing.

That happened for real: the "open the connection editor" button was wired to
``_open_connection_editor(self)``, and every click printed a TypeError while
the editor never opened.

This test needs GTK to import, but creates no window and touches no display
beyond what ``Gtk.init`` requires; run it under a bare Xvfb or skip it.  It
inspects the source instead of instantiating the window, so it is cheap and
catches the mistake at review time rather than at click time.

    python3 -I tools/test_ui_signals.py
"""

from __future__ import annotations

import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WINDOW = os.path.join(ROOT, "pdanet_linux", "ui", "window.py")
#: Every file that connects a handler to a widget signal.  A file left out of
#: this list is a file this test says nothing about, which is what happened to
#: the author's link rows when they moved into the About window.
UI_FILES = (
    WINDOW,
    os.path.join(ROOT, "pdanet_linux", "ui", "about.py"),
    os.path.join(ROOT, "pdanet_linux", "ui", "tray_helper.py"),
)

PASSED = 0
FAILED = 0

#: Signals whose handlers GTK calls with the emitting widget appended.
#: ``activated`` is Adw.ActionRow's, which is what the author's link rows use;
#: it was missing here until those rows were added, so a handler declared
#: without the row would have passed this test and failed on click.
WIDGET_SIGNALS = {"clicked", "toggled", "changed", "activate", "activated",
                  "switch-page", "row-activated", "notify::visible"}


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}{(' — ' + detail) if detail else ''}")


def bound_methods(tree: ast.AST) -> dict[str, ast.FunctionDef]:
    """Map method name -> definition, for every class in the module."""
    found: dict[str, ast.FunctionDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    found[item.name] = item
    return found


def accepted_positional(func: ast.FunctionDef) -> int:
    """How many positional args the method takes, not counting ``self``."""
    args = func.args
    total = len(args.posonlyargs) + len(args.args)
    if args.vararg is not None:
        return 10**6  # *args swallows the widget
    return max(0, total - 1)  # minus self


def inspect(path: str) -> tuple[int, dict[str, ast.FunctionDef]]:
    """Check every handler in ``path``; return how many, and its methods."""
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)
    methods = bound_methods(tree)
    wired = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute) or node.func.attr != "connect":
            continue
        if len(node.args) < 2:
            continue
        signal = node.args[0]
        if not (isinstance(signal, ast.Constant)
                and isinstance(signal.value, str)
                and signal.value in WIDGET_SIGNALS):
            continue

        handler = node.args[1]
        if isinstance(handler, ast.Lambda):
            args = handler.args
            ok = args.vararg is not None or len(args.args) >= 1
            check(f"lambda handler for '{signal.value}' takes the widget", ok,
                  "a lambda with no parameters will raise TypeError")
            wired += 1
            continue
        if not (isinstance(handler, ast.Attribute) and handler.attr in methods):
            continue

        wired += 1
        func = methods[handler.attr]
        takes = accepted_positional(func)
        check(f"{handler.attr} accepts the widget for '{signal.value}'",
              takes >= 1,
              f"def {handler.attr}(...) takes {takes + 1} positional "
              "argument(s) including self; GTK will pass 2")
    return wired, methods


def main() -> int:
    total = 0
    window_methods: dict[str, ast.FunctionDef] = {}
    for path in UI_FILES:
        name = os.path.relpath(path, os.path.join(ROOT, "pdanet_linux", "ui"))
        print(f"[every GTK signal handler accepts the widget argument: {name}]")
        wired, methods = inspect(path)
        total += wired
        check(f"{name}: at least one handler was inspected", wired > 0, str(wired))
        if path == WINDOW:
            window_methods = methods

    wired = total
    print("\n[the specific regression that reached the user]")
    editor = window_methods.get("_open_connection_editor")
    check("_open_connection_editor exists", editor is not None)
    if editor is not None:
        check("_open_connection_editor can be called with a widget",
              accepted_positional(editor) >= 1,
              "GTK passes the button to 'clicked' handlers")

    print(f"\nUI SIGNALS: {PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
