# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Headless RecipientEntry: local suggestions, keyboard navigation,
debounced + stale-guarded directory search, `;` separators, group expansion,
and the RecipientSource cache/pool plumbing."""

import unittest

import gi_setup

_skip = unittest.skipUnless(gi_setup.AVAILABLE,
                            "GTK/Adw typelibs unavailable (headless build)")

if gi_setup.AVAILABLE:
    from gi.repository import Gdk, GLib, Gtk

    from cloudy.core.cache import MemoryCache
    from cloudy.widgets import recipient_entry
    from cloudy.widgets.recipient_entry import RecipientEntry, RecipientSource


def _pump(ms=400):
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, loop.quit)
    loop.run()


class FakeSource:
    remote_enabled = True

    def __init__(self):
        self.searches = []
        self.listeners = []
        self.results = {"ann": [{"name": "Annie Dir", "email": "annie@corp.com",
                                 "kind": "directory"}]}

    def candidates(self):
        return [{"name": "Ann Peak", "email": "ann@corp.com", "kind": "contact"},
                {"name": "Bob Stone", "email": "bob@corp.com", "kind": "person"},
                {"name": "Family", "email": "", "kind": "group", "group_id": "g1"},
                {"name": "All Staff", "email": "all@corp.com", "kind": "group"}]

    def connect_changed(self, cb):
        self.listeners.append(cb)

    def search(self, query):
        self.searches.append(query)
        return self.results.get(query.lower(), [])

    def expand(self, cand):
        return [{"name": "Kid", "email": "kid@x.com"},
                {"name": "Ann Peak", "email": "ann@corp.com"}]


@_skip
class TestRecipientEntry(unittest.TestCase):
    def setUp(self):
        Gtk.init_check()
        self.source = FakeSource()
        self.entry = RecipientEntry(self.source)
        self.win = Gtk.Window()
        self.win.set_child(self.entry)
        self.addCleanup(self.win.destroy)

    def key(self, keyval, state=0):
        return self.entry._on_key(None, keyval, 0, state)

    def test_local_suggestions_rank_and_exclude_present(self):
        self.entry.set_text("ann@corp.com; b")
        self.assertEqual([c["email"] for c in self.entry._items], ["bob@corp.com"])
        self.entry.set_text("ann@corp.com, a")
        self.assertNotIn("ann@corp.com", [c["email"] for c in self.entry._items])

    def test_keyboard_navigation_and_pick(self):
        self.entry.set_text("a")
        self.assertGreaterEqual(len(self.entry._items), 2)
        first = self.entry.selected_candidate()
        self.assertTrue(self.key(Gdk.KEY_Down))
        self.assertIsNot(self.entry.selected_candidate(), first)
        self.assertTrue(self.key(Gdk.KEY_Up))
        self.assertIs(self.entry.selected_candidate(), first)
        self.assertTrue(self.key(Gdk.KEY_Up))  # wraps to the last
        self.key(Gdk.KEY_Down)
        self.entry.set_text("bob@x.com; bo")
        self.assertTrue(self.key(Gdk.KEY_Tab))
        self.assertEqual(self.entry.get_text(),
                         "bob@x.com; Bob Stone <bob@corp.com>, ")
        self.assertFalse(self.entry.suggestions_visible())

    def test_escape_closes_and_keys_pass_through_when_closed(self):
        self.entry.set_text("bo")
        self.assertTrue(self.key(Gdk.KEY_Escape))
        self.assertFalse(self.entry.suggestions_visible())
        self.assertFalse(self.key(Gdk.KEY_Escape))  # reaches the window now
        self.assertFalse(self.key(Gdk.KEY_Return))

    def test_debounced_directory_search_merges_results(self):
        self.entry.set_text("a")
        self.entry.set_text("an")
        self.entry.set_text("ann")
        _pump(500)
        self.assertEqual(self.source.searches, ["ann"])  # one call, last query
        emails = [c["email"] for c in self.entry._items]
        self.assertIn("annie@corp.com", emails)
        self.assertEqual(emails[0], "ann@corp.com")  # local stays first
        self.entry.set_text("x")
        self.entry.set_text("ann")
        _pump(400)
        self.assertEqual(self.source.searches, ["ann"])  # answered from memo

    def test_single_char_never_hits_the_directory(self):
        self.entry.set_text("a")
        _pump(400)
        self.assertEqual(self.source.searches, [])

    def test_stale_remote_result_does_not_redraw_a_newer_query(self):
        self.entry.set_text("bo")
        gen = self.entry._gen
        self.entry.set_text("bob")  # typed on
        before = list(self.entry._items)
        self.entry._on_remote(gen - 1, "zzz",
                              [{"name": "Zed", "email": "z@x", "kind": "directory"}],
                              None)
        self.assertEqual(self.entry._items, before)
        self.assertIn("zzz", self.entry._remote)  # memoized for later
        self.entry._on_remote(self.entry._gen, "bob", None, "Graph 403: nope")
        self.assertEqual(self.entry._items, before)  # errors are silent

    def test_group_without_address_expands_to_members(self):
        self.entry.set_text("ann@corp.com, fam")
        self.assertEqual(self.entry._items[0]["name"], "Family")
        self.key(Gdk.KEY_Return)
        _pump(300)
        self.assertEqual(self.entry.get_text(),
                         "ann@corp.com, Kid <kid@x.com>, ")  # Ann not doubled

    def test_distribution_list_inserts_address_or_expands_with_ctrl(self):
        self.entry.set_text("all")
        self.key(Gdk.KEY_Return)
        self.assertEqual(self.entry.get_text(), "All Staff <all@corp.com>, ")
        self.entry.set_text("all")
        self.key(Gdk.KEY_Return, Gdk.ModifierType.CONTROL_MASK)
        _pump(300)
        self.assertEqual(self.entry.get_text(),
                         "Kid <kid@x.com>, Ann Peak <ann@corp.com>, ")

    def test_failed_expansion_restores_and_reports(self):
        errors = []
        self.entry.on_error = errors.append
        self.source.expand = lambda cand: (_ for _ in ()).throw(RuntimeError("x"))
        self.entry.set_text("fam")
        self.key(Gdk.KEY_Return)
        _pump(300)
        self.assertEqual(self.entry.get_text(), "fam")
        self.assertTrue(errors)


class _App:
    def __init__(self):
        self.cache = MemoryCache()


class _Acct:
    id = "acc"


@_skip
class TestRecipientSource(unittest.TestCase):
    def test_uses_cached_pool_and_notifies(self):
        app = _App()
        app.cache.set(recipient_entry.pool_key(_Acct()),
                      [{"name": "Ann", "email": "ann@x.com", "kind": "person"},
                       {"name": "ANN dup", "email": "ANN@x.com"}])
        src = RecipientSource(app, _Acct())
        seen = []
        src.connect_changed(lambda: seen.append(1))
        src.load()  # fresh cache → no fetch
        self.assertEqual([c["email"] for c in src.candidates()], ["ann@x.com"])
        self.assertEqual(seen, [1])

    def test_fetches_pool_when_missing(self):
        app = _App()
        src = RecipientSource(app, _Acct())

        class Client:
            def list_contacts(self):
                return [{"name": "Bo", "email": "bo@x", "kind": "contact"}]

        src._client = lambda: Client()
        src.load()
        _pump(300)
        self.assertEqual([c["email"] for c in src.candidates()], ["bo@x"])
        self.assertIsNotNone(app.cache.get("acc:contacts:pool"))


if __name__ == "__main__":
    unittest.main()
