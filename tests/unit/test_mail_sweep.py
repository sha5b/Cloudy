# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Headless sweep of the Mail list's live-refresh pagination merge.

Drives the real ``MailView`` against a fake mail client (injected through the
app's per-account client cache, like ``test_chat_sweep`` does for Chat):
page 1 loads, "Load older" pulls page 2, then a notifier-style
``refresh_live`` must MERGE the fresh page 1 into the loaded list — new mail
on top, older pages kept, the "Load older" cursor and the row selection
intact — instead of snapping the list back to page one. The pure merge
helper (``_merge_message_pages``) is covered separately below.
"""

import unittest
import unittest.mock

import gi_setup  # pins GI versions; exposes AVAILABLE

if gi_setup.AVAILABLE:
    from gi.repository import GLib, Gtk

_skip = unittest.skipUnless(gi_setup.AVAILABLE,
                            "GTK/Adw typelibs unavailable (headless build)")

if gi_setup.AVAILABLE:
    from cloudy.core.account_registry import Account
    from cloudy.core.cache import MemoryCache
    from cloudy.widgets import compose_view
    from cloudy.widgets.mail_view import MailView, _merge_message_pages, reply_defaults
    from fakes import FakeRegistry, FakeSettings


def _pump(ms: int = 400) -> None:
    """Run a short main loop so queued idles (run_async callbacks) land."""
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, loop.quit)
    loop.run()


class _FakeApp:
    def __init__(self):
        self.settings = FakeSettings()
        self.registry = FakeRegistry()
        self.cache = MemoryCache()
        self.notifier = None  # MailView getattr-guards this
        self._clients = {}

    def get_account_client(self, account):
        return self._clients.get(account.id)

    def set_account_client(self, account, client):
        self._clients[account.id] = client


class _FakeWindow:
    def __init__(self, app):
        self._app = app
        self.folders = {}
        self.toasts = []

    def get_application(self):
        return self._app

    def add_toast(self, message):
        self.toasts.append(str(message))

    def add_undo_toast(self, message, on_undo, **_kw):
        self.toasts.append(str(message))
        self.undo = on_undo

    def last_mail_folder(self, account_id):
        return self.folders.get(account_id)

    def remember_mail_folder(self, account_id, folder_id):
        self.folders[account_id] = folder_id

    def sign_in_account(self, account):
        pass


def _mail(mid, day, **extra):
    row = {"id": mid, "subject": f"Subject {mid}",
           "from": "Ann Peak <ann@corp.com>", "preview": "preview",
           "received": f"2026-08-{day:02d}T09:00:00Z", "is_read": True}
    row.update(extra)
    return row


class FakeMailClient:
    """The mail surface MailView uses, over two in-memory pages."""

    def __init__(self):
        self.page1 = []
        self.page2 = []
        self.token1 = "p2"      # cursor page 1 hands out
        self.token2 = "p3"      # cursor page 2 hands out

    def list_folders(self):
        return [{"id": "INBOX", "name": "Inbox", "well_known": "inbox",
                 "unread": 0}]

    def list_messages_page(self, folder, *, query=None, page_token=None,
                           filter_kind=None):
        self.calls.append(("list", folder, query, filter_kind))
        if page_token:
            return list(self.page2), self.token2
        return list(self.page1), self.token1

    def get_message(self, mid):
        known = {m["id"]: m for m in self.page1 + self.page2}
        base = known.get(mid, {"id": mid})
        return dict(base, body="", body_html=False)

    def mark_read(self, mid, read):
        self.calls.append(("mark_read", mid, read))

    # -- recorded write paths (see the action/compose sweeps below) --------
    @property
    def calls(self):
        if not hasattr(self, "_calls"):
            self._calls = []
        return self._calls

    def archive_message(self, mid):
        self.calls.append(("archive", mid))
        return f"new-{mid}"

    def move_message(self, mid, dest, *, from_folder=None):
        self.calls.append(("move", mid, dest, from_folder))
        return f"new-{mid}"

    def delete_message(self, mid, *, permanent=False):
        self.calls.append(("delete", mid, permanent))
        return f"new-{mid}"

    def set_junk(self, mid, junk=True):
        self.calls.append(("junk", mid, junk))
        return mid

    def set_flag(self, mid, flagged=True):
        self.calls.append(("flag", mid, flagged))

    def send_mail(self, **kw):
        self.calls.append(("send", kw))

    def reply_mail(self, mid, body, **kw):
        self.calls.append(("reply", mid, body, kw))

    def forward_mail(self, mid, to, comment="", **kw):
        self.calls.append(("forward", mid, to, comment, kw))

    def save_draft(self, **kw):
        self.calls.append(("save_draft", kw))
        return {"id": kw.get("draft_id") or "D-new"}

    def send_draft(self, draft_id):
        self.calls.append(("send_draft", draft_id))

    def delete_draft(self, draft_id):
        self.calls.append(("delete_draft", draft_id))

    def list_contacts(self):
        return []

    def fetch_mail_attachment(self, mid, att_id):
        return b"FILE-" + att_id.encode()


@_skip
class TestMergeMessagePages(unittest.TestCase):
    """The pure helper: fresh page 1 merged into the loaded list by id."""

    def test_fresh_page_replaces_its_copies_and_prepends_new_mail(self):
        existing = [_mail("a", 27), _mail("b", 26), _mail("c", 25)]
        fresh = [_mail("n", 28), _mail("a", 27, subject="updated")]
        merged = _merge_message_pages(existing, fresh)
        self.assertEqual([m["id"] for m in merged], ["n", "a", "b", "c"])
        self.assertEqual(merged[1]["subject"], "updated")  # fresh copy wins

    def test_older_loaded_pages_are_kept(self):
        existing = [_mail("a", 27), _mail("b", 20)]  # b paged in via Load older
        fresh = [_mail("a2", 26), _mail("a", 25)]
        merged = _merge_message_pages(existing, fresh)
        self.assertEqual([m["id"] for m in merged], ["a2", "a", "b"])

    def test_cached_mail_newer_than_the_page_window_is_dropped(self):
        # The fresh page is authoritative for the newest window: a cached
        # message in it that the page no longer returns moved/vanished.
        existing = [_mail("ghost", 28)]
        fresh = [_mail("a", 27), _mail("b", 26)]
        merged = _merge_message_pages(existing, fresh)
        self.assertEqual([m["id"] for m in merged], ["a", "b"])

    def test_empty_fresh_page_clears_the_list(self):
        merged = _merge_message_pages([_mail("a", 27), _mail("b", 20)], [])
        self.assertEqual(merged, [])


class _MailSweepBase(unittest.TestCase):
    def setUp(self):
        Gtk.init_check()
        # Never read/write the developer's real ~/.config/cloudy/mail-view.json
        # (a "Group by Conversation" left on there would change every row key).
        for name, value in (("load_mail_view_prefs", {}),
                            ("store_mail_view_prefs", None)):
            patcher = unittest.mock.patch(
                f"cloudy.core.mailtools.{name}", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = _FakeApp()
        self.window = _FakeWindow(self.app)
        self.client = FakeMailClient()
        self.account = Account.from_dict(
            {"id": "g-1", "display_name": "me@gmail.com",
             "provider": "google", "signed_in": True})
        self.app.registry._accounts = [self.account]
        self.app.set_account_client(self.account, self.client)
        self.view = MailView(self.window, self.account)
        # run_async drops callbacks for unrooted widgets — parent the view in a
        # real (never-shown) window so it has a root, like the live app.
        self.host = Gtk.Window()
        self.host.set_child(self.view)
        self.addCleanup(self.host.destroy)

    def _reload(self):
        """Seed-then-load: the constructor already fetched the (empty) fake
        page, so re-trigger the load after the test seeds its data."""
        self.view._load_async()
        _pump()

    def _row_ids(self):
        return [r._mid for r in self.view._message_rows()]


@_skip
class TestLiveRefreshKeepsPagination(_MailSweepBase):
    def test_refresh_live_merges_instead_of_collapsing(self):
        self.client.page1 = [_mail(f"m{i}", 28 - i) for i in range(1, 6)]   # 27..23
        self.client.page2 = [_mail(f"m{i}", 28 - i) for i in range(6, 11)]  # 22..18
        self._reload()
        self.assertEqual(self._row_ids(), ["m1", "m2", "m3", "m4", "m5"])
        self.assertEqual(self.view._next_token, "p2")

        self.view._load_more()
        _pump()
        self.assertEqual(self._row_ids(), [f"m{i}" for i in range(1, 11)])
        self.assertEqual(self.view._next_token, "p3")

        # A poll spots new mail: it lands on top of page 1 and the server's
        # page-1 cursor has moved on. The live refresh must merge — not snap
        # the list back to page one or reset the "Load older" cursor.
        self.client.page1 = [_mail("m0", 28)] + self.client.page1
        self.client.token1 = "p2-moved"
        self.view.refresh_live()
        _pump()

        self.assertEqual(self._row_ids(), [f"m{i}" for i in range(0, 11)])
        self.assertEqual(self.view._next_token, "p3")  # cursor survived
        cached = self.app.cache.get(f"{self.account.id}:messages:INBOX")
        self.assertEqual([m["id"] for m in cached[0]],
                         [f"m{i}" for i in range(0, 11)])

    def test_refresh_live_preserves_selection(self):
        self.client.page1 = [_mail(f"m{i}", 28 - i) for i in range(1, 6)]
        self.client.page2 = [_mail(f"m{i}", 28 - i) for i in range(6, 11)]
        self._reload()
        self.view._load_more()
        _pump()

        self.view._list.select_row(self.view._rows_by_id["m7"])
        _pump()  # the reader fetch for the newly selected message
        self.assertEqual(self.view._selected_mids(), ["m7"])

        self.client.page1 = [_mail("m0", 28)] + self.client.page1
        self.view.refresh_live()
        _pump()

        self.assertEqual(self.view._selected_mids(), ["m7"])
        self.assertEqual(self.view._open_mid, "m7")  # reader untouched


@_skip
class TestAuditRegressions(_MailSweepBase):
    def test_select_all_skips_filtered_out_rows(self):
        # Ctrl+A → Delete in "Unread" (a filter over the Inbox) must not reach
        # the read messages the filter hides.
        self.client.page1 = [_mail("r1", 27), _mail("u1", 26, is_read=False)]
        self._reload()
        self.view._folder_id = "unread"
        self.view._list.invalidate_filter()
        self.assertEqual(self._row_ids(), ["u1"])

    def test_placeholder_drops_stale_row_handles(self):
        self.client.page1 = [_mail(f"m{i}", 28 - i) for i in range(1, 4)]
        self._reload()
        self.assertIsNotNone(self.view._more_row)
        self.view._set_placeholder("Loading…")
        self.assertIsNone(self.view._more_row)
        self.assertEqual(self.view._rows_by_id, {})
        # …so the next render doesn't remove a detached row (Gtk-CRITICAL).
        self._reload()
        self.assertEqual(self._row_ids(), ["m1", "m2", "m3"])

    def test_stale_shared_folder_error_ignored(self):
        self.view._source = "shared"
        self.view._ctx_current = {"id": "now@x.com"}
        self.view._folder_dd.set_sensitive(True)
        self.view._on_shared_folders("old@x.com", None, "Graph 500: boom")
        self.assertTrue(self.view._folder_dd.get_sensitive())



@_skip
class TestReplyDefaults(unittest.TestCase):
    MSG = {"from": "Ann Peak <ann@corp.com>",
           "to": "me@corp.com, Bob <bob@corp.com>",
           "cc": "Carol <carol@corp.com>, ann@corp.com"}

    def test_reply_goes_to_sender(self):
        self.assertEqual(reply_defaults(self.MSG, "me@corp.com", False),
                         ("Ann Peak <ann@corp.com>", ""))

    def test_reply_all_adds_to_and_cc_without_me_or_dupes(self):
        to, cc = reply_defaults(self.MSG, "ME@corp.com", True)
        self.assertEqual(to, "Ann Peak <ann@corp.com>, Bob <bob@corp.com>")
        self.assertEqual(cc, "Carol <carol@corp.com>")

    def test_reply_to_header_wins(self):
        msg = dict(self.MSG, reply_to="list@corp.com")
        self.assertEqual(reply_defaults(msg, "me@corp.com", False)[0],
                         "list@corp.com")

    def test_own_sent_message_replies_to_its_recipients(self):
        msg = {"from": "Me <me@corp.com>", "to": "Bob <bob@corp.com>"}
        self.assertEqual(reply_defaults(msg, "me@corp.com", False)[0],
                         "Bob <bob@corp.com>")

    def test_shared_mailbox_address_excluded(self):
        msg = {"from": "Ann <ann@corp.com>", "to": "ops@corp.com, x@corp.com"}
        to, _cc = reply_defaults(msg, ["me@corp.com", "ops@corp.com"], True)
        self.assertNotIn("ops@corp.com", to)


@_skip
class TestMailActionSweep(_MailSweepBase):
    def _open(self, mid):
        self.view.open_message(mid)
        _pump()

    def test_archive_removes_row_and_undo_moves_back(self):
        self.client.page1 = [_mail("a", 27), _mail("b", 26)]
        self._reload()
        self._open("a")
        self.view._archive(["a"])
        self.assertEqual(self._row_ids(), ["b"])
        self.assertIsNone(self.view._open_mid)  # reader cleared
        _pump()
        self.assertIn(("archive", "a"), self.client.calls)
        self.window.undo()
        _pump()
        self.assertIn(("move", "new-a", "INBOX", None), self.client.calls)

    def test_delete_undo_untrashes_into_source_folder(self):
        self.client.page1 = [_mail("a", 27)]
        self._reload()
        self.view._delete(["a"])
        _pump()
        self.assertIn(("delete", "a", False), self.client.calls)
        self.window.undo()
        _pump()
        self.assertIn(("move", "new-a", "INBOX", "TRASH"), self.client.calls)

    def test_context_actions_cover_multi_selection(self):
        self.client.page1 = [_mail("a", 27, is_read=False), _mail("b", 26)]
        self._reload()
        labels = [label for label, _cb in self.view._message_actions(["a", "b"])]
        self.assertIn("Mark as Read", labels)        # any unread → mark read
        self.assertIn("Archive", labels)             # Gmail inbox
        self.assertIn("Mark as Junk", labels)
        self.assertIn("Move to Trash", labels)
        dict(self.view._message_actions(["a", "b"]))["Mark as Read"]()
        _pump()
        self.assertIn(("mark_read", "a", True), self.client.calls)
        self.assertIn(("mark_read", "b", True), self.client.calls)

    def test_filter_is_server_side_and_unread_folder_filters(self):
        self.client.page1 = [_mail("a", 27)]
        self._reload()
        self.view._filter_dd.set_selected(2)  # Flagged
        _pump()
        self.assertEqual(self.client.calls[-1][-1], "flagged")
        self.view._filter_dd.set_selected(0)
        _pump()
        self.view._select_folder("unread")
        _pump()
        self.assertEqual(self.client.calls[-1][1:], ("INBOX", "", "unread"))

    def test_unread_view_keeps_open_message_listed(self):
        self.client.page1 = [_mail("u1", 27, is_read=False),
                             _mail("u2", 26, is_read=False)]
        self._reload()
        self.view._select_folder("unread")
        _pump()
        self._open("u1")  # marks it read
        self.assertIn("u1", self._row_ids())
        self._open("u2")
        self.assertNotIn("u1", self._row_ids())

    def test_reader_shows_conversation_strip(self):
        self.client.page1 = [_mail("a", 27, conversation_id="T1")]
        self.client.get_conversation = lambda mid, cid: [
            _mail("a0", 20, preview="earlier"), _mail("a", 27)]
        self._reload()
        self._open("a")
        _pump()
        from gi.repository import Gtk

        def find(widget):
            if isinstance(widget, Gtk.Expander):
                return widget
            child = widget.get_first_child()
            while child is not None:
                hit = find(child)
                if hit is not None:
                    return hit
                child = child.get_next_sibling()
            return None

        expander = find(self.view._reader)
        self.assertIsNotNone(expander)
        self.assertIn("2 messages", expander.get_label())

    def test_more_and_folder_menus_build(self):
        self.client.page1 = [_mail("a", 27)]
        self._reload()
        self._open("a")
        self.view._build_more_menu(self.view._more_btn)
        self.assertIsNotNone(self.view._more_btn.get_popover())
        self.view._build_folder_menu(self.view._folder_menu_btn)
        self.assertIsNotNone(self.view._folder_menu_btn.get_popover())


@_skip
class TestComposeSweep(_MailSweepBase):
    """Reply/forward edits reach the client; autosave creates one draft,
    reuses it, and removes it once sent."""

    def setUp(self):
        super().setUp()
        self.windows = []
        patcher = unittest.mock.patch.object(
            compose_view.ComposeWindow, "present",
            lambda win: self.windows.append(win))
        patcher.start()
        self.addCleanup(patcher.stop)
        app_patch = unittest.mock.patch.object(
            compose_view.ComposeWindow, "set_application", lambda *a: None)
        app_patch.start()
        self.addCleanup(app_patch.stop)

    def _open_first(self):
        self.client.page1 = [_mail("a", 27, to="me@gmail.com, bob@x.com",
                                   cc="carol@x.com")]
        self._reload()
        self.view.open_message("a")
        _pump()

    def test_reply_all_prefills_and_sends_edited_fields(self):
        self._open_first()
        self.view._open_reply(reply_all=True)
        win = self.windows[-1]
        self.assertIn("ann@corp.com", win._to.get_text())
        self.assertIn("bob@x.com", win._to.get_text())
        self.assertEqual(win._cc.get_text(), "carol@x.com")
        win._to.set_text("zed@x.com")
        win._cc.set_text("")
        win._bcc.set_text("hidden@x.com")
        win._subject.set_text("Re: edited")
        win._send()
        _pump()
        reply = [c for c in self.client.calls if c[0] == "reply"][-1]
        kw = reply[3]
        self.assertEqual(kw["to"], ["zed@x.com"])
        self.assertEqual(kw["cc"], [])
        self.assertEqual(kw["bcc"], ["hidden@x.com"])
        self.assertEqual(kw["subject"], "Re: edited")
        self.assertTrue(kw["reply_all"])

    def test_forward_subject_is_editable_and_sent(self):
        self._open_first()
        self.view._on_forward_clicked(None)
        win = self.windows[-1]
        self.assertTrue(win._subject.get_editable())
        win._to.set_text("z@x.com")
        win._subject.set_text("Fwd: mine")
        win._send()
        _pump()
        fwd = [c for c in self.client.calls if c[0] == "forward"][-1]
        self.assertEqual(fwd[2], ["z@x.com"])
        self.assertEqual(fwd[4]["subject"], "Fwd: mine")

    def test_autosave_creates_then_updates_then_cleans_up(self):
        self.view._on_compose_clicked(None)
        win = self.windows[-1]
        win._to.set_text("a@x.com")
        win._subject.set_text("Hello")
        win._autosave_tick()
        _pump()
        win._subject.set_text("Hello again")
        win._autosave_tick()
        _pump()
        saves = [c[1] for c in self.client.calls if c[0] == "save_draft"]
        self.assertEqual(len(saves), 2)
        self.assertIsNone(saves[0]["draft_id"])
        self.assertEqual(saves[1]["draft_id"], "D-new")  # same draft updated
        win._autosave_tick()  # unchanged → no save
        _pump()
        self.assertEqual(len([c for c in self.client.calls
                              if c[0] == "save_draft"]), 2)
        win._on_sent(None, None)
        _pump()
        self.assertIn(("delete_draft", "D-new"), self.client.calls)

    def test_resumed_draft_keeps_html_and_files_and_sends_as_draft(self):
        draft = _mail("d1", 27, body="<p>Hi <b>there</b></p>", body_html=True,
                      to="a@x.com", attachments=[{"id": "F1", "name": "f.pdf",
                                                  "content_type": "application/pdf"}])
        self.client.get_message = lambda mid: dict(draft)
        self.view._folder_id = "DRAFT"
        self.view.open_message("d1")
        _pump()
        win = self.windows[-1]
        self.assertEqual([a["name"] for a in win._attachments], ["f.pdf"])
        self.assertIn("<b>there</b>", win._editor.get_html()[0])
        win._send()
        _pump()
        save = [c[1] for c in self.client.calls if c[0] == "save_draft"][-1]
        self.assertEqual(save["draft_id"], "d1")
        self.assertEqual([a["name"] for a in save["attachments"]], ["f.pdf"])
        self.assertIn(("send_draft", "d1"), self.client.calls)
        # The resumed draft is never deleted by the composer.
        self.assertFalse(any(c[0] == "delete_draft" for c in self.client.calls))

    def test_size_limit_blocks_oversized_gmail_send(self):
        self.view._on_compose_clicked(None)
        win = self.windows[-1]
        win._to.set_text("a@x.com")
        win._stage_attachment(b"x" * (26 * 1024 * 1024), "application/zip", "a.zip")
        win._send()
        self.assertFalse(win._sending)  # refused before any network work
        _pump()
        self.assertFalse(any(c[0] == "send" for c in self.client.calls))
        # …while a normal-size message does go out.
        win._remove_attachment(win._attachments[0])
        win._send()
        _pump()
        self.assertTrue(any(c[0] == "send" for c in self.client.calls))


@_skip
class TestScheduleHelpers(unittest.TestCase):
    def test_presets_are_future_mornings(self):
        from datetime import datetime

        now = datetime(2026, 10, 16, 15, 0)  # a Friday
        presets = compose_view.schedule_presets(now)
        self.assertEqual(presets[0][1], datetime(2026, 10, 17, 8, 0))
        self.assertEqual(presets[1][1], datetime(2026, 10, 19, 8, 0))  # Monday

    def test_utc_iso(self):
        from datetime import datetime, timezone

        local = datetime(2026, 10, 17, 8, 0)
        expect = local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(compose_view.to_utc_iso(local), expect)


if __name__ == "__main__":
    unittest.main()
