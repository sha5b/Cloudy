# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Make the Cloudy logo follow the system colour scheme.

The logo ships in two variants (both bundled as resources): a dark sheep for
light backgrounds and a light sheep for dark ones. Icon themes have no
dark/light mechanism for app icons, so:

  * **in-app** (About dialog) we pick the variant by name —
    ``icon_name()`` — from ``Adw.StyleManager.dark``;
  * **system-wide** (dash, app grid, window switcher) we keep a per-user copy
    of the matching variant in ``$XDG_DATA_HOME/icons/hicolor``, which shadows
    the installed icon, and rewrite it whenever the scheme flips. GNOME Shell
    watches the icon theme directories and repaints.

Outside a Flatpak only: the sandbox can't write the host's icon directory, so
there the installed (light) icon stays. Best-effort throughout — a failure
never affects the app.
"""

from __future__ import annotations

import os
from pathlib import Path

from gi.repository import Gio, GLib

_RES = "/io/github/sha5b/Cloudy/icons/{dir}/apps/{app_id}-{variant}.{ext}"
#: Raster sizes we also shadow (pre-rendered in the resources): a PNG in the
#: system theme would otherwise win exactly-sized lookups (48 px dash, …).
_PNG_SIZES = (16, 24, 32, 48, 64, 128, 256, 512)


def variant(dark: bool) -> str:
    """``on-dark`` (light sheep) for a dark scheme, else ``on-light``."""
    return "on-dark" if dark else "on-light"


def icon_name(app_id: str, dark: bool) -> str:
    """Themed icon name for the in-app logo (resolved from the resources)."""
    return f"{app_id}-{variant(dark)}"


def _user_icon_root() -> Path:
    return Path(GLib.get_user_data_dir()) / "icons" / "hicolor"


def sync_system_icon(app_id: str, dark: bool) -> bool:
    """Write the variant matching ``dark`` over the user-level app icon.

    Returns True when files were (re)written. No-op inside Flatpak and when
    the matching variant is already in place (a marker records which one)."""
    if os.path.exists("/.flatpak-info"):
        return False
    want = variant(dark)
    root = _user_icon_root()
    marker = root / f".{app_id}.variant"
    try:
        if marker.read_text().strip() == want:
            return False
    except OSError:
        pass
    files = {root / "scalable" / "apps" / f"{app_id}.svg":
             _RES.format(dir="scalable", app_id=app_id, variant=want, ext="svg")}
    for n in _PNG_SIZES:
        files[root / f"{n}x{n}" / "apps" / f"{app_id}.png"] = _RES.format(
            dir=f"{n}x{n}", app_id=app_id, variant=want, ext="png")
    try:
        blobs = {dst: Gio.resources_lookup_data(
                     res, Gio.ResourceLookupFlags.NONE).get_data()
                 for dst, res in files.items()}
    except GLib.Error:
        return False  # resources not registered (e.g. tests) — leave it be
    try:
        for dst, data in blobs.items():
            _write_atomic(dst, data)
        _write_atomic(marker, want.encode())
        # Bump the theme dir mtime so icon caches notice the change at once.
        os.utime(root, None)
    except OSError:
        return False
    return True


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
