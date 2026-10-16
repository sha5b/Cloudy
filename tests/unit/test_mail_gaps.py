# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Headless sweep of the 2026-10 mail gaps in the real MailView: threaded
(conversation) list with incremental updates, sort params + Gmail's hidden
sort, Focused/Other filter, Block sender / Move to Other menu entries, the
reader's Unsubscribe button, the print fallback text, and the rich signature
reaching the composer."""

import unittest
import unittest.mock

import gi_setup

_skip = unittest.skipUnless(gi_setup.AVAILABLE,
                            "GTK/Adw typelibs unavailable (headless build)")

if gi_setup.AVAILABLE:
    from gi.repository import Gtk

    from cloudy.core.account_registry import Account
    from cloudy.widgets import compose_view, message_view
    from test_mail_sweep import FakeMailClient, _FakeApp, _FakeWindow, _pump
else:  # the classes below must still be definable for the skip to apply
    FakeMailClient = object


def _msg(mid, conv, day, **extra):
    row = {"id": mid, "subject": f"S {conv or mid}", "conversation_id": conv,
           "from": "Ann Peak <ann@corp.com>", "preview": "p", "is_read": True,
           "received": f"2026-10-{day:02d}T09:00:00Z"}
    row.update(extra)
    return row


class SortRecordingClient(FakeMailClient):
    def list_messages_page(self, folder, *, query=None, page_token=None,
                           filter_kind=None, sort=None):
        self.calls.append(("list", folder, query, filter_kind, sort))
        if page_token:
            return list(self.page2), self.token2
        return list(self.page1), self.token1


class _Base(unittest.TestCase):
    provider = "google"
    address = "me@gmail.com"
    prefs = {}

    def setUp(self):
        Gtk.init_check()
        self.stored = []
        p1 = unittest.mock.patch("cloudy.core.mailtools.load_mail_view_prefs",
                                 return_value=dict(self.prefs))
        p2 = unittest.mock.patch("cloudy.core.mailtools.store_mail_view_prefs",
                                 side_effect=lambda prefs, *a: self.stored.append(prefs))
        for p in (p1, p2):
            p.start()
            self.addCleanup(p.stop)
        self.app = _FakeApp()
        self.window = _FakeWindow(self.app)
        self.client = SortRecordingClient()
        self.account = Account.from_dict(
            {"id": "acc-1", "display_name": self.address,
             "provider": self.provider, "signed_in": True})
        self.app.registry._accounts = [self.account]
        self.app.set_account_client(self.account, self.client)
        from cloudy.widgets.mail_view import MailView

        self.view = MailView(self.window, self.account)
        self.host = Gtk.Window()
        self.host.set_child(self.view)
        self.addCleanup(self.host.destroy)

    def reload(self):
        self.view._load_async()
        _pump()

    def keys(self):
        out = []
        child = self.view._list.get_first_child()
        while child is not None:
            if getattr(child, "_patch_key", None):
                out.append(child._patch_key)
            child = child.get_next_sibling()
        return out


@_skip
class TestThreadedList(_Base):
    prefs = {"threaded": True}

    def seed(self):
        self.client.page1 = [_msg("a3", "A", 9), _msg("b1", "B", 8),
                             _msg("a2", "A", 7, is_read=False), _msg("a1", "A", 5)]
        self.client.page2 = [_msg("a0", "A", 2), _msg("c1", "", 1)]
        self.reload()

    def test_groups_by_conversation_with_count_badge(self):
        self.seed()
        self.assertEqual(self.keys(), ["thread:A", "b1"])
        head = self.view._rows_by_id["a3"]
        self.assertEqual(head._count_lbl.get_label(), "3")
        self.assertTrue(head._count_lbl.get_visible())
        self.assertTrue(head._expander.get_visible())
        self.assertTrue(head._unread)  # a2 is unread
        # Older members of a collapsed thread resolve to its head row.
        self.assertIs(self.view._rows_by_id["a1"], head)

    def test_expand_collapse_and_actions_cover_the_thread(self):
        self.seed()
        head = self.view._rows_by_id["a3"]
        self.view._list.select_row(head)
        self.assertEqual(self.view._selected_mids(), ["a3", "a2", "a1"])
        head._expander.emit("clicked")
        self.assertEqual(self.keys(), ["thread:A", "a2", "a1", "b1"])
        self.assertIs(self.view._rows_by_id["a3"], head)  # row reused
        child = self.view._rows_by_id["a2"]
        self.assertIn("cloudy-thread-child", child.get_css_classes())
        self.view._list.unselect_all()
        self.view._list.select_row(self.view._rows_by_id["a3"])
        self.assertEqual(self.view._selected_mids(), ["a3"])  # open → own id
        head._expander.emit("clicked")
        self.assertEqual(self.keys(), ["thread:A", "b1"])

    def test_load_older_and_live_refresh_stay_incremental(self):
        self.seed()
        head = self.view._rows_by_id["a3"]
        self.view._load_more()
        _pump()
        self.assertEqual(self.keys(), ["thread:A", "b1", "c1"])
        self.assertEqual(head._count_lbl.get_label(), "4")
        self.assertIs(self.view._rows_by_id["a3"], head)
        # A reply lands: the thread's head moves to the new newest message
        # but keeps its row (same key), and nothing is duplicated.
        self.client.page1 = [_msg("a4", "A", 10)] + self.client.page1
        self.view.refresh_live()
        _pump()
        self.assertEqual(self.keys(), ["thread:A", "b1", "c1"])
        self.assertIs(self.view._rows_by_id["a4"], head)
        self.assertEqual(head._mid, "a4")
        self.assertEqual(head._count_lbl.get_label(), "5")

    def test_removing_messages_regroups(self):
        self.seed()
        self.view._remove_rows(["a3", "a2"], self.view._cache_key())
        self.assertEqual(self.keys(), ["b1", "a1"])  # A shrank to a single

    def test_toggling_threading_persists_and_rebuilds(self):
        self.seed()
        self.view._set_threaded(False)
        self.assertEqual(self.keys(), ["a3", "b1", "a2", "a1"])
        self.assertEqual(self.stored[-1]["threaded"], False)


@_skip
class TestGmailHasNoSort(_Base):
    def test_sort_param_never_sent_and_menu_has_no_sort(self):
        self.reload()
        self.assertTrue(all(c[4] is None for c in self.client.calls
                            if c[0] == "list"))
        self.assertFalse(self.view._can_sort())
        btn = Gtk.MenuButton()
        self.view._build_view_menu(btn)
        labels = _labels(btn.get_popover())
        self.assertNotIn("Sender", labels)
        self.assertIn("Group by Conversation", labels)
        self.assertIn("Filters…", labels)
        self.assertNotIn("Focused", [k for k, _l in self.view._filters])


@_skip
class TestOutlookSortAndFocused(_Base):
    provider = "microsoft"
    address = "me@contoso.com"

    def test_sort_is_sent_and_persisted_per_account(self):
        self.view._set_sort("from")
        _pump()
        last = [c for c in self.client.calls if c[0] == "list"][-1]
        self.assertEqual(last[4], "from")
        self.assertEqual(self.stored[-1]["sort"], {"acc-1": "from"})
        self.assertTrue(self.view._transient())  # not merged into the cache
        # A sorted list doesn't live-merge (it would scramble the order).
        n = len(self.client.calls)
        self.view.refresh_live()
        _pump()
        self.assertFalse([c for c in self.client.calls[n:] if c[0] == "list"])

    def test_focused_filter_and_menu_entries(self):
        keys = [k for k, _l in self.view._filters]
        self.assertIn("focused", keys)
        self.view._filter_dd.set_selected(keys.index("other"))
        _pump()
        last = [c for c in self.client.calls if c[0] == "list"][-1]
        self.assertEqual(last[3], "other")
        msg = _msg("m1", "", 3, focused="other", **{"from": "News <news@x.com>"})
        self.view._messages_by_id = {"m1": msg}
        self.view._folder_items = [{"id": "inbox", "well_known": "inbox"}]
        self.view._folder_id = "inbox"
        labels = [lbl for lbl, _cb in self.view._message_actions(["m1"]) if lbl]
        self.assertIn("Move to Focused", labels)
        self.assertIn("Block Sender…", labels)

    def test_no_block_for_own_mail(self):
        msg = _msg("m1", "", 3, **{"from": "Me <me@contoso.com>"})
        self.view._messages_by_id = {"m1": msg}
        labels = [lbl for lbl, _cb in self.view._message_actions(["m1"]) if lbl]
        self.assertNotIn("Block Sender…", labels)


@_skip
class TestReaderExtras(unittest.TestCase):
    def setUp(self):
        Gtk.init_check()

    def test_unsubscribe_button_only_with_a_link_and_handler(self):
        got = []
        msg = {"subject": "News", "from": "a@b", "body": "", "unsubscribe":
               {"mailto": "mailto:u@l", "https": "", "one_click": False}}
        box = message_view.build_message_content(msg, on_unsubscribe=got.append)
        btn = _find_button(box, "Unsubscribe")
        self.assertIsNotNone(btn)
        btn.emit("clicked")
        self.assertEqual(got, [msg["unsubscribe"]])
        self.assertIsNone(_find_button(
            message_view.build_message_content(dict(msg, unsubscribe=None),
                                               on_unsubscribe=got.append),
            "Unsubscribe"))

    def test_print_fallback_text_and_paging(self):
        text = message_view.message_print_text(
            {"subject": "Hi", "from": "Ann <a@x>", "to": "b@x",
             "body": "<p>one</p><p>two</p>", "body_html": True})
        self.assertTrue(text.startswith("Hi\nFrom: Ann <a@x>\nTo: b@x"))
        self.assertIn("one", text)
        pages = message_view.print_text_pages("\n".join(map(str, range(10))), 4)
        self.assertEqual([len(p) for p in pages], [4, 4, 2])
        self.assertIsNone(message_view.find_webview(Gtk.Box()))

    def test_signature_html(self):
        acct = Account.from_dict({"id": "a", "signature": "Ann\n<CTO>"})
        self.assertIn("Ann<br>&lt;CTO&gt;", compose_view.signature_html(acct))
        acct.signature_html = "<b>Ann</b>"
        self.assertIn("<b>Ann</b>", compose_view.signature_html(acct))
        self.assertEqual(compose_view.signature_html(Account.from_dict({"id": "b"})), "")
        self.assertEqual(Account.from_dict(acct.to_dict()).signature_html,
                         "<b>Ann</b>")


def _labels(widget) -> list:
    out = []
    stack = [widget]
    while stack:
        w = stack.pop()
        if isinstance(w, (Gtk.Button, Gtk.CheckButton)) and w.get_label():
            out.append(w.get_label())
        child = w.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return out


def _find_button(widget, label):
    stack = [widget]
    while stack:
        w = stack.pop()
        if isinstance(w, Gtk.Button) and w.get_label() == label:
            return w
        child = w.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return None


if __name__ == "__main__":
    unittest.main()
