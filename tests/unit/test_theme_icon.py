# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""The system app icon follows the colour scheme via a user-level copy."""

import tempfile
import unittest
import unittest.mock
from pathlib import Path

from gi.repository import Gio, GLib

from cloudy.core import theme_icon

APP = "io.github.sha5b.Cloudy"


def _fake_lookup(path, _flags):
    # Content = the resource path, so the test can tell which variant landed.
    return GLib.Bytes.new(path.encode())


class TestThemeIcon(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "icons" / "hicolor"
        self.patches = [
            unittest.mock.patch.object(theme_icon, "_user_icon_root",
                                       return_value=self.root),
            unittest.mock.patch.object(theme_icon.os.path, "exists",
                                       return_value=False),  # not Flatpak
            unittest.mock.patch.object(Gio, "resources_lookup_data",
                                       side_effect=_fake_lookup),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _icon(self, rel):
        return (self.root / rel).read_text()

    def test_writes_matching_variant_for_every_size(self):
        self.assertTrue(theme_icon.sync_system_icon(APP, dark=False))
        self.assertIn("on-light", self._icon(f"scalable/apps/{APP}.svg"))
        for n in theme_icon._PNG_SIZES:
            self.assertIn(f"{n}x{n}/apps/{APP}-on-light.png",
                          self._icon(f"{n}x{n}/apps/{APP}.png"))

    def test_flips_with_the_scheme_and_skips_when_unchanged(self):
        theme_icon.sync_system_icon(APP, dark=False)
        self.assertFalse(theme_icon.sync_system_icon(APP, dark=False))
        self.assertTrue(theme_icon.sync_system_icon(APP, dark=True))
        self.assertIn("on-dark", self._icon(f"scalable/apps/{APP}.svg"))

    def test_missing_resources_leave_disk_untouched(self):
        with unittest.mock.patch.object(
                Gio, "resources_lookup_data",
                side_effect=GLib.Error("no such resource")):
            self.assertFalse(theme_icon.sync_system_icon(APP, dark=True))
        self.assertFalse(self.root.exists())

    def test_in_app_icon_name(self):
        self.assertEqual(theme_icon.icon_name(APP, True), f"{APP}-on-dark")
        self.assertEqual(theme_icon.icon_name(APP, False), f"{APP}-on-light")


if __name__ == "__main__":
    unittest.main()
