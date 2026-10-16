# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""The account header after the tab-bar redesign: at most five tabs (Files,
Mail, Calendar, Chat, Board; Mail first-shown), Activity behind a bell with
an attention badge, Contacts in its own window, and the deep links that
still say "activity" / "contacts" routed to those surfaces. Plus the
Contacts view's server sources (Directory default, read-only entries,
explained empty states)."""

import os
import tempfile
import unittest

import gi_setup

_skip = unittest.skipUnless(gi_setup.AVAILABLE,
                            "GTK/Adw typelibs unavailable (headless build)")

if gi_setup.AVAILABLE:
    from gi.repository import Gtk

    from cloudy.core.account_registry import Account
    from cloudy.widgets.account_header import (
        DEFAULT_TAB,
        TAB_ORDER,
        AccountSurfacesMixin,
        BellButton,
        account_tabs,
        initial_tab,
    )
    from cloudy.widgets.activity_view import attention_count
    from cloudy.widgets.contacts_view import ContactsView
    from cloudy.widgets.contacts_window import load_size, store_size
    from test_contacts_view import FakeContactsClient, _c, _labels
    from test_mail_sweep import _FakeApp, _FakeWindow, _pump

ALL_CAPS = ["files", "mail", "calendar", "contacts", "chat", "teams"]


@_skip
class TestTabs(unittest.TestCase):
    def test_at_most_five_tabs_in_order(self):
        tabs = account_tabs(ALL_CAPS)
        self.assertEqual(tabs, ["files", "mail", "calendar", "chat", "teams"])
        self.assertLessEqual(len(TAB_ORDER), 5)
        self.assertNotIn("activity", tabs)
        self.assertNotIn("contacts", tabs)

    def test_personal_accounts_drop_chat_and_board(self):
        self.assertEqual(account_tabs(ALL_CAPS, is_personal=True),
                         ["files", "mail", "calendar"])

    def test_initial_tab_prefers_remembered_then_mail(self):
        tabs = account_tabs(ALL_CAPS)
        self.assertEqual(DEFAULT_TAB, "mail")
        self.assertEqual(initial_tab(tabs), "mail")
        self.assertEqual(initial_tab(tabs, "chat"), "chat")
        self.assertEqual(initial_tab(tabs, "activity"), "mail")  # no longer a tab
        self.assertEqual(initial_tab(["files"]), "files")
        self.assertIsNone(initial_tab([]))


class _FakeStack:
    def __init__(self, names):
        self.names, self.visible = set(names), None

    def get_child_by_name(self, name):
        return object() if name in self.names else None

    def set_visible_child_name(self, name):
        self.visible = name


class _FakeSplit:
    def __init__(self):
        self.shown = False

    def set_show_sidebar(self, value):
        self.shown = value


if gi_setup.AVAILABLE:
    class _Host(AccountSurfacesMixin):
        """The window's routing without its compiled template."""

        def __init__(self):
            self._surfaces_init()
            self._account_shown = None
            self._account_stack = _FakeStack(["files", "mail", "calendar"])
            self._activity_split = _FakeSplit()
            self.opened_contacts = []

        def _select_sidebar_account(self, account_id):
            self._account_shown = account_id

        def open_contacts(self, account, *, pick_fn=None, source=None):
            self.opened_contacts.append(account.id)


@_skip
class TestDeepLinks(unittest.TestCase):
    def setUp(self):
        self.host = _Host()
        self.account = Account.from_dict({"id": "a1", "display_name": "me@contoso.com",
                                          "provider": "microsoft", "signed_in": True})

    def test_activity_opens_the_bell_panel(self):
        self.host.open_account_tab(self.account, "activity")
        self.assertTrue(self.host._activity_split.shown)
        self.assertIsNone(self.host._account_stack.visible)

    def test_contacts_opens_the_window(self):
        self.host.open_account_tab(self.account, "contacts")
        self.assertEqual(self.host.opened_contacts, ["a1"])
        self.assertIsNone(self.host._account_stack.visible)

    def test_tabs_still_switch(self):
        self.host.open_account_tab(self.account, "calendar")
        self.assertEqual(self.host._account_stack.visible, "calendar")
        self.host.open_account_tab(self.account, "teams")  # absent: ignored
        self.assertEqual(self.host._account_stack.visible, "calendar")


@_skip
class TestBell(unittest.TestCase):
    def test_attention_count(self):
        items = [
            {"kind": "invite", "attention": True},
            {"kind": "invite", "attention": False},
            {"kind": "mention", "when": "2026-10-16T10:00:00Z"},
            {"kind": "reaction", "when": "2026-10-16T08:00:00Z"},
            {"kind": "mail", "attention": True},
            {"kind": "chat", "attention": True},
        ]
        self.assertEqual(attention_count(items), 3)
        self.assertEqual(attention_count(items, "2026-10-16T09:00:00Z"), 2)
        self.assertEqual(attention_count(items, "2026-10-16T11:00:00Z"), 1)
        self.assertEqual(attention_count([]), 0)

    def test_opening_the_panel_marks_mentions_seen(self):
        host = _Host()
        host._account_shown = "a1"
        host._bell = BellButton()
        host._on_activity_items("a1", [
            {"kind": "mention", "when": "2020-01-01T00:00:00Z"},
            {"kind": "invite", "attention": True}])
        self.assertEqual(host._bell.count, 2)
        self.assertTrue(host._bell.badge.get_visible())
        host._on_activity_shown("a1", True)
        self.assertEqual(host._bell.count, 1)  # the invite still needs a reply

    def test_badge_hidden_at_zero(self):
        bell = BellButton()
        bell.set_count(0)
        self.assertFalse(bell.badge.get_visible())
        bell.set_count(120)
        self.assertEqual(bell.badge.get_text(), "99+")


if gi_setup.AVAILABLE:
    class _DirectoryClient(FakeContactsClient):
        def __init__(self):
            super().__init__()
            self.people = [_c("U1", "Ann Peak", "ann@contoso.com", source="directory",
                              read_only=True, job_title="CTO"),
                           _c("U2", "Bob Stone", "bob@contoso.com", source="directory",
                              read_only=True)]
            self.frequent = []
            self.created = []

        def list_directory_page(self, page_token=None, *, limit=999):
            self.calls.append(("directory", page_token))
            return list(self.people), None

        def search_directory_users(self, query, *, limit=50):
            self.calls.append(("dsearch", query))
            return [p for p in self.people if query.lower() in p["name"].lower()]

        def list_frequent_page(self, page_token=None, *, limit=100):
            return list(self.frequent), None

        def search_frequent(self, query, *, limit=50):
            return []

        def user_photo(self, uid):
            return None

        def create_contact(self, fields, *, group_id=""):
            self.created.append(fields)
            return dict(fields, id="new")


@_skip
class TestDirectorySource(unittest.TestCase):
    def setUp(self):
        Gtk.init_check()
        self.app = _FakeApp()
        self.window = _FakeWindow(self.app)
        self.client = _DirectoryClient()
        self.account = Account.from_dict({"id": "acc-1", "display_name": "me@contoso.com",
                                          "provider": "microsoft", "signed_in": True})
        self.app.set_account_client(self.account, self.client)
        self.view = ContactsView(self.window, self.account, standalone=True)
        self.host = Gtk.Window()
        self.host.set_child(self.view)
        self.addCleanup(self.host.destroy)
        _pump()

    def ids(self):
        out, child = [], self.view._list.get_first_child()
        while child is not None:
            if getattr(child, "_cid", None):
                out.append(child._cid)
            child = child.get_next_sibling()
        return out

    def test_work_account_opens_on_the_directory(self):
        self.assertEqual(self.view.source, "directory")
        self.assertEqual(self.view._sources, ["directory", "frequent", "mine"])
        self.assertEqual(self.ids(), ["U1", "U2"])
        self.assertIsNotNone(self.app.cache.get("acc-1:contacts:list:directory"))
        self.assertFalse(self.view._group_dd.get_visible())  # My Contacts only

    def test_directory_card_is_read_only_with_save(self):
        self.view.open_contact("U1")
        self.assertFalse(self.view._edit_btn.get_visible())
        self.assertFalse(self.view._delete_btn.get_visible())
        self.assertTrue(self.view._save_btn.get_visible())
        self.view.save_to_my_contacts()
        _pump()
        self.assertEqual(self.client.created[0]["emails"][0]["address"],
                         "ann@contoso.com")
        self.assertNotIn("id", self.client.created[0])
        self.assertIn("Saved to My Contacts", self.window.toasts)

    def test_server_search_uses_the_directory(self):
        self.view._search.set_text("bob")
        self.view._on_search_activate(self.view._search)
        _pump()
        self.assertIn(("dsearch", "bob"), self.client.calls)
        self.assertEqual(self.ids(), ["U2"])

    def test_empty_frequent_explains_and_points_to_directory(self):
        self.view.set_source("frequent")
        _pump()
        self.assertEqual(self.view._list_stack.get_visible_child_name(), "status")
        labels = _labels(self.view._status_bin)
        self.assertIn("Show Directory", labels)
        self.view.set_source("mine")
        _pump()
        self.assertEqual(self.ids(), ["1", "2", "3"])
        self.assertTrue(self.view._edit_btn.get_visible())

    def test_scope_error_offers_sign_in_again(self):
        def boom(*_a, **_k):
            raise RuntimeError("not signed in (no token for the requested scopes)")

        self.client.list_directory_page = boom
        self.view.reload()
        _pump()
        self.assertEqual(self.view._list_stack.get_visible_child_name(), "status")
        self.assertIn("Sign In Again", _labels(self.view._status_bin))

    def test_pick_mode_adds_recipient(self):
        picked = []
        view = ContactsView(self.window, self.account, pick_fn=picked.append)
        host = Gtk.Window()
        host.set_child(view)
        self.addCleanup(host.destroy)
        _pump()
        view.open_contact("U2")
        labels = _labels(view._card)
        self.assertIn("Add to Recipients", labels)
        self.assertNotIn("New Event", labels)  # no side trips in pick mode
        view.pick_contact()
        self.assertEqual(picked[0]["id"], "U2")


@_skip
class TestConsumerGoogleDefault(unittest.TestCase):
    def test_gmail_opens_on_other_contacts(self):
        Gtk.init_check()
        app = _FakeApp()
        window = _FakeWindow(app)

        class Client(FakeContactsClient):
            def list_other_contacts_page(self, page_token=None, *, limit=500):
                return [_c("people/o1", "Zoe", "zoe@x.com", source="other",
                           read_only=True)], None

            def search_other_contacts(self, query, *, limit=30):
                return []

        account = Account.from_dict({"id": "g", "display_name": "me@gmail.com",
                                     "provider": "google", "signed_in": True})
        app.set_account_client(account, Client())
        view = ContactsView(window, account)
        host = Gtk.Window()
        host.set_child(view)
        self.addCleanup(host.destroy)
        _pump()
        self.assertEqual(view.source, "other")
        self.assertEqual(view._sources, ["other", "mine"])


@_skip
class TestRecipientAddressBook(unittest.TestCase):
    def test_add_recipient_appends(self):
        from cloudy.widgets.recipient_entry import RecipientEntry

        entry = RecipientEntry()
        entry.set_text("bob@x.com")
        entry.add_recipient({"name": "Ann Peak",
                             "emails": [{"address": "ann@x.com", "label": ""}]})
        self.assertEqual(entry.get_text(), "bob@x.com, Ann Peak <ann@x.com>, ")
        entry.add_recipient({"name": "Ann", "email": "ANN@x.com"})  # duplicate
        self.assertEqual(entry.get_text(), "bob@x.com, Ann Peak <ann@x.com>, ")
        opened = []
        entry.enable_address_book(opened.append)
        self.assertEqual(entry.get_icon_name(Gtk.EntryIconPosition.SECONDARY),
                         "x-office-address-book-symbolic")


class TestContactsWindowSize(unittest.TestCase):
    def test_size_round_trip_and_defaults(self):
        if not gi_setup.AVAILABLE:
            self.skipTest("GTK/Adw typelibs unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cloudy", "contacts-window.json")
            self.assertEqual(load_size(path), (960, 680))
            store_size(700, 500, path)
            self.assertEqual(load_size(path), (700, 500))
            store_size(100, 100, path)  # below the minimum: ignored on load
            self.assertEqual(load_size(path), (960, 680))


if __name__ == "__main__":
    unittest.main()
