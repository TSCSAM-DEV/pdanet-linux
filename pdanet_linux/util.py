"""Small helpers shared across the app."""

from __future__ import annotations

import os
from pathlib import Path

# Resource directories -------------------------------------------------------

PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent
ICON_DIR = PROJECT_ROOT / "data" / "icons"
UI_DIR = PACKAGE_ROOT / "ui"


def icon_path(name: str) -> str:
    """Absolute path to a bundled icon, or an empty string if missing."""
    candidate = ICON_DIR / name
    return str(candidate) if candidate.exists() else ""


def css_path() -> str:
    candidate = UI_DIR / "style.css"
    return str(candidate) if candidate.exists() else ""


def format_bytes(count: int) -> str:
    """Human-readable byte count using binary units."""
    if count < 0:
        return "0 B"
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TiB"


def format_duration(seconds: float) -> str:
    """Compact h:mm:ss / m:ss duration."""
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def apk_candidates() -> list[Path]:
    """Where a PdaNet.apk might be found for installation."""
    paths: list[Path] = []
    env = os.environ.get("PDANET_APK")
    if env:
        paths.append(Path(env))
    paths.append(PROJECT_ROOT / "data" / "PdaNet.apk")
    paths.append(Path.home() / ".local" / "share" / "pdanet-linux" / "PdaNet.apk")
    paths.append(Path.home() / "Downloads" / "PdaNet.apk")
    return [p for p in paths if p.exists()]
