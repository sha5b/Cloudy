# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Mount lifecycle: daemons outlive the app, shared files survive concurrency."""

import tempfile
import threading
import types
import unittest
import unittest.mock
from pathlib import Path

from cloudy.modules.microsoft365 import mounts as mounts_mod
from cloudy.modules.microsoft365.mounts import MountManager


class _FakeState:
    def __init__(self, mounted=()):
        self.mounted = set(mounted)

    def refresh_blocking(self):
        return False

    def refresh_table_blocking(self):
        return False

    def is_mounted(self, path):
        return str(path) in self.mounted

    def health(self, path):
        return "active" if self.is_mounted(path) else "absent"


class TestDetachedMount(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patches = [
            unittest.mock.patch.object(mounts_mod, "_in_flatpak", return_value=False),
            unittest.mock.patch.object(mounts_mod, "log_root",
                                       return_value=self.root / "logs"),
            unittest.mock.patch.object(mounts_mod, "_bookmarks_file",
                                       return_value=self.root / "bookmarks"),
            unittest.mock.patch.object(mounts_mod, "_SCOPE_PREFIX", None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _mount(self, scope_ok: bool):
        state = _FakeState()
        calls = []

        def fake_run(argv, **_kw):
            calls.append(list(argv))
            if argv[:2] == ["systemd-run", "--user"] and argv[-1] == "true":
                return unittest.mock.Mock(returncode=0 if scope_ok else 1)
            # The mount itself: pretend it came up.
            state.mounted.add(str(self.root / "mnt" / "Drive"))
            return unittest.mock.Mock(returncode=0)

        mgr = MountManager()
        with unittest.mock.patch.object(mounts_mod, "_mount_state", return_value=state), \
             unittest.mock.patch.object(mounts_mod.subprocess, "run", side_effect=fake_run), \
             unittest.mock.patch.object(MountManager, "_rclone_binary",
                                        return_value="/usr/bin/rclone"):
            info = mgr.mount(name="Drive", remote="Drive--acc",
                             backend=mounts_mod.RCLONE, base=self.root / "mnt")
        return info, calls[-1]

    def test_daemon_runs_in_its_own_scope(self):
        """D-Bus-activated Cloudy runs in a unit whose cgroup is killed on
        quit; the rclone daemon must live in its own scope to survive it."""
        info, argv = self._mount(scope_ok=True)
        self.assertTrue(info.active)
        self.assertEqual(argv[:3], ["systemd-run", "--user", "--scope"])
        self.assertIn("/usr/bin/rclone", argv)
        self.assertEqual(argv[-1], "--daemon")

    def test_falls_back_to_plain_daemon_without_systemd(self):
        _info, argv = self._mount(scope_ok=False)
        self.assertEqual(argv[0], "/usr/bin/rclone")

    def test_mount_flags_favour_cached_listings(self):
        with unittest.mock.patch.object(MountManager, "_rclone_binary",
                                        return_value="/usr/bin/rclone"):
            argv = MountManager().rclone_mount_argv("r", self.root / "mnt" / "D")
        self.assertEqual(argv[argv.index("--dir-cache-time") + 1], "24h")
        self.assertIn("--poll-interval", argv)  # what makes the long cache safe


class TestConcurrentFileWrites(unittest.TestCase):
    def test_parallel_bookmarks_and_records_are_not_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with unittest.mock.patch.object(mounts_mod, "_bookmarks_file",
                                            return_value=root / "bookmarks"), \
                 unittest.mock.patch.object(mounts_mod, "_mount_state_file",
                                            return_value=root / "mounts.json"):
                mgr = MountManager()

                def work(i):
                    mgr.add_bookmark(root / f"m{i}", f"m{i}")
                    drive = types.SimpleNamespace(name=f"d{i}", id="", kind="")
                    mounts_mod.record_mount("acc", drive, mountpoint=str(root / f"m{i}"))

                threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(len(mgr.bookmark_paths()), 16)
                self.assertEqual(len(mounts_mod.load_mount_records()), 16)


if __name__ == "__main__":
    unittest.main()
