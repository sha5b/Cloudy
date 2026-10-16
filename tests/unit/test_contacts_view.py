# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Headless sweep of the real ContactsView against a fake client: paging,
A–Z sections, type-ahead filter, server search, groups, the contact card's
actions per provider, delete, the scope-error "Sign In Again" path, and the
editor's field collection."""

import unittest

import gi_setup

_skip = unittest.skipUnless(gi_setup.AVAILABLE,
                            "GTK/Adw typelibs unavailable (headless build)")

if gi_setup.AVAILABLE:
    from gi.repository import Gtk

    from cloudy.core.account_registry import Account
    from cloudy.widgets.contact_editor import ContactEditorWindow
    from cloudy.widgets.contacts_view import ContactsView
    from test_mail_sweep import _FakeApp, _FakeWindow, _pump


def _c(cid, name, email="", **extra):
    row = {"id": cid, "name": name, "given_name": "", "surname": "",
           "emails": [{"address": email, "label": ""}] if email else [],
           "phones": [], "company": "", "job_title": "", "department": "",
           "notes": "", "groups": [], "photo_url": "", "etag": ""}
    row.update(extra)
    return row


class FakeContactsClient:
    def __init__(self):
        self.calls = []
        self.page1 = [_c("1", "Ann Peak", "ann@x.com", company="Corp"),
                      _c("2", "Anton", "anton@x.com"), _c("3", "Bob", "bob@x.com")]
        self.page2 = [_c("4", "Carla", "carla@x.com"), _c("5", "42 Club")]
        self.error = None

    def list_contact_groups(self):
        return [{"id": "G1", "name": "Family", "kind": "group", "count": 2}]

    def list_contacts_page(self, page_token=None, *, folder_id="", limit=100):
        self.calls.append(("page", page_token, folder_id))
        if self.error:
            raise RuntimeError(self.error)
        if folder_id:
            return [self.page1[0]], None
        if page_token:
            return list(self.page2), None
        return list(self.page1), "T2"

    def search_contacts(self, query, *, folder_id="", limit=50):
        self.calls.append(("search", query, folder_id))
        return [self.page2[0]]

    def delete_contact(self, cid):
        self.calls.append(("delete", cid))

    def contact_photo(self, cid):
        return None


class _Base(unittest.TestCase):
    provider = "microsoft"
    address = "me@contoso.com"

    def setUp(self):
        Gtk.init_check()
        self.app = _FakeApp()
        self.window = _FakeWindow(self.app)
        self.client = FakeContactsClient()
        self.account = Account.from_dict(
            {"id": "acc-1", "display_name": self.address,
             "provider": self.provider, "signed_in": True})
        self.app.set_account_client(self.account, self.client)
        self.view = ContactsView(self.window, self.account)
        self.host = Gtk.Window()
        self.host.set_child(self.view)
        self.addCleanup(self.host.destroy)
        _pump()

    def ids(self):
        return [r._cid for r in self._rows()]

    def _rows(self):
        out, child = [], self.view._list.get_first_child()
        while child is not None:
            if getattr(child, "_cid", None):
                out.append(child)
            child = child.get_next_sibling()
        return out


@_skip
class TestContactsView(_Base):
    def test_first_page_groups_and_cache(self):
        self.assertEqual(self.ids(), ["1", "2", "3"])
        self.assertEqual(self.view._next_token, "T2")
        self.assertTrue(self.view._group_dd.get_visible())
        cached = self.app.cache.get("acc-1:contacts:list:all")
        self.assertEqual(len(cached[0]["items"]), 3)

    def test_load_more_appends_and_sections(self):
        self.view.load_more()
        _pump()
        self.assertEqual(self.ids(), ["1", "2", "3", "4", "5"])
        self.assertIsNone(self.view._next_token)
        rows = self._rows()
        self.assertEqual([r._letter for r in rows], ["A", "A", "B", "C", "#"])
        self.assertIsNotNone(rows[0].get_header())
        self.assertIsNone(rows[1].get_header())  # same letter

    def test_type_ahead_filter_and_server_search(self):
        self.view._search.set_text("corp")
        self.view._on_search_changed(self.view._search)
        self.assertEqual(self.view.visible_ids(), ["1"])
        self.view._on_search_activate(self.view._search)
        _pump()
        self.assertIn(("search", "corp", ""), self.client.calls)
        self.assertEqual(self.ids(), ["4"])
        self.view._search.set_text("")
        self.view._on_search_changed(self.view._search)
        _pump()
        self.assertEqual(self.ids(), ["1", "2", "3"])

    def test_group_switch_lists_members(self):
        self.view._group_dd.set_selected(1)
        _pump()
        self.assertIn(("page", None, "G1"), self.client.calls)
        self.assertEqual(self.ids(), ["1"])

    def test_card_actions_for_work_account(self):
        self.view.open_contact("1")
        labels = _labels(self.view._card)
        for want in ("Email", "Chat", "New Event"):
            self.assertIn(want, labels)
        self.assertTrue(self.view._edit_btn.get_sensitive())
        self.view.load_more()
        _pump()
        self.view.open_contact("5")  # no address → no actions
        labels = _labels(self.view._card)
        self.assertNotIn("Email", labels)

    def test_delete_removes_row_and_invalidates(self):
        self.view.open_contact("2")
        self.view.delete_contact("2")
        _pump()
        self.assertIn(("delete", "2"), self.client.calls)
        self.assertEqual(self.ids(), ["1", "3"])
        self.assertIsNone(self.app.cache.get("acc-1:contacts:list:all"))
        self.assertFalse(self.view._edit_btn.get_sensitive())


@_skip
class TestGoogleCardHasNoChat(_Base):
    provider = "google"
    address = "me@gmail.com"

    def test_no_chat_for_google(self):
        self.view.open_contact("1")
        labels = _labels(self.view._card)
        self.assertIn("Email", labels)
        self.assertNotIn("Chat", labels)


@_skip
class TestScopeError(unittest.TestCase):
    def test_scope_error_offers_sign_in_again(self):
        Gtk.init_check()
        app = _FakeApp()
        window = _FakeWindow(app)
        client = FakeContactsClient()
        client.error = "not signed in (no token for the requested scopes)"
        account = Account.from_dict({"id": "a", "display_name": "me@x.com",
                                     "provider": "google", "signed_in": True})
        app.set_account_client(account, client)
        view = ContactsView(window, account)
        host = Gtk.Window()
        host.set_child(view)
        self.addCleanup(host.destroy)
        _pump()
        # A full-pane status page now replaces the list (not a list row).
        self.assertEqual(view._list_stack.get_visible_child_name(), "status")
        self.assertIn("Sign In Again", _labels(view._status_bin))


@_skip
class TestContactEditor(unittest.TestCase):
    def test_collect_keeps_extras_and_etag(self):
        Gtk.init_check()
        app = None
        contact = _c("1", "Ann Peak", "ann@x.com", given_name="Ann", surname="Peak",
                     etag="E1",
                     emails=[{"address": f"{i}@x", "label": ""} for i in range(4)],
                     phones=[{"number": "1", "type": "mobile"},
                             {"number": "2", "type": "mobile"}])
        class Parent:
            def get_application(self):
                return None

        del app
        win = ContactEditorWindow(Parent(), save_fn=lambda f: f,
                                  contact=contact)
        self.addCleanup(win.destroy)
        win.surname.set_text("Peak-Smith")
        win.phones["work"].set_text("+49 30")
        fields = win.collect()
        self.assertEqual(fields["name"], "Ann Peak-Smith")
        self.assertEqual([e["address"] for e in fields["emails"]],
                         ["0@x", "1@x", "2@x", "3@x"])
        self.assertEqual(fields["phones"], [{"number": "1", "type": "mobile"},
                                            {"number": "+49 30", "type": "work"},
                                            {"number": "2", "type": "mobile"}])
        self.assertEqual(fields["etag"], "E1")


def _labels(widget) -> list:
    out, stack = [], [widget]
    while stack:
        w = stack.pop()
        for getter in ("get_label",):
            if isinstance(w, (Gtk.Button, Gtk.Label)) and getattr(w, getter)():
                out.append(getattr(w, getter)())
        if hasattr(w, "get_label") and type(w).__name__ == "ButtonContent":
            out.append(w.get_label())
        child = w.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return out


if __name__ == "__main__":
    unittest.main()
