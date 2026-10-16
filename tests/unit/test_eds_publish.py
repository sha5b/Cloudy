# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cloudy.core import eds_publish


class TestVevent(unittest.TestCase):
    def test_timed_event_has_required_dtstamp(self):
        block = eds_publish._vevent("u1", {
            "subject": "Standup", "start": "2026-03-02T09:00:00Z",
            "end": "2026-03-02T09:15:00Z"})
        self.assertIn("UID:u1", block)
        self.assertRegex(block, r"DTSTAMP:\d{8}T\d{6}Z")
        self.assertIn("DTSTART:20260302T090000Z", block)


class TestIndexVersion(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        path = Path(self._tmp.name) / "eds_uids.json"
        self.path = path
        patcher = mock.patch.object(eds_publish, "_uid_index_path",
                                    return_value=path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_no_index_needs_no_reset(self):
        with mock.patch.object(eds_publish, "_reset_eds_calendar") as reset:
            self.assertTrue(eds_publish._ensure_fresh_calendar(object()))
        reset.assert_not_called()

    def test_stale_index_triggers_reset(self):
        # _load_uid_index substitutes the current version for a stale file, so
        # the freshness check must read the raw stored version.
        self.path.write_text(json.dumps({"_version": 1, "a:2026-01": ["x"]}))
        with mock.patch.object(eds_publish, "_reset_eds_calendar",
                               return_value=True) as reset:
            self.assertTrue(eds_publish._ensure_fresh_calendar(object()))
        reset.assert_called_once()

    def test_current_index_no_reset(self):
        eds_publish._save_uid_index({})
        with mock.patch.object(eds_publish, "_reset_eds_calendar") as reset:
            self.assertTrue(eds_publish._ensure_fresh_calendar(object()))
        reset.assert_not_called()


if __name__ == "__main__":
    unittest.main()
