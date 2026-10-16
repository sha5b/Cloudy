# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Teams-parity regressions for the Chat tab, driven headlessly against the
FakeChatClient from the sweep: scroll anchoring + "new messages" pill, gap
recovery, received files/code/cards/GIFs, reaction toggles, real replies,
any-file sends (path streaming, drop, GIF-as-file, progress), markdown,
pins, hide/leave, importance and forward bodies."""

import io
import os
import tempfile
import unittest
import unittest.mock

import gi_setup

if gi_setup.AVAILABLE:
    from gi.repository import Gdk, Gio, Gtk

    from test_chat_sweep import _chat, _ChatSweepBase, _msg, _pump, _walk

_skip = unittest.skipUnless(gi_setup.AVAILABLE,
                            "GTK/Adw typelibs unavailable (headless build)")


def _gif(frames: int = 4) -> bytes:
    from PIL import Image

    imgs = [Image.new("RGB", (40, 40), (i * 60 % 255, 80, 160))
            for i in range(frames)]
    buf = io.BytesIO()
    imgs[0].save(buf, format="GIF", save_all=True, append_images=imgs[1:],
                 duration=40, loop=0)
    return buf.getvalue()


def _labels(widget):
    return [w.get_text() for w in _walk(widget) if isinstance(w, Gtk.Label)]


class _Base(_ChatSweepBase if gi_setup.AVAILABLE else unittest.TestCase):
    def _open(self, messages=None, chat=None, members=None):
        self.client.chats_page1 = [chat or _chat("c1", "Ann Peak", member_ids=["u1"])]
        self.client.pages["c1"] = messages if messages is not None else [
            _msg("m1", "one"), _msg("m2", "two")]
        self.client.members["c1"] = members or [
            {"id": "u1", "name": "Ann Peak", "membership_id": "mem1",
             "email": "ann@corp.com"}]
        self._reload_chats()
        self.view.open_chat("c1")
        _pump(500)


@_skip
class TestScrollParity(_Base):
    def test_incoming_while_scrolled_up_holds_position_and_counts(self):
        self._open()
        adj = self.view._thread_scroll.get_vadjustment()
        adj.configure(0.0, 0.0, 1000.0, 10.0, 100.0, 200.0)
        adj.set_value(300.0)  # the user scrolled up to read history
        self.assertFalse(self.view._autoscroll)

        self.client.pages["c1"].append(_msg("m3", "new one"))
        msgs, tok = self.client.list_chat_messages_page("c1")
        self.view._on_poll("c1", (msgs, tok), None)
        # The new bubble lands below: the thread grows by its height. The
        # text being read must not move (it used to scroll up by that height).
        adj.configure(adj.get_value(), 0.0, 1150.0, 10.0, 100.0, 200.0)
        self.assertAlmostEqual(adj.get_value(), 300.0)
        self.assertEqual(self.view._unseen, 1)
        self.assertTrue(self.view._to_bottom_btn.get_visible())
        self.assertIn("1 new message", _labels(self.view._to_bottom_btn))

        # Older history then prepended still keeps the view anchored.
        self.view._pin_value = None
        anchor = adj.get_upper() - adj.get_value()
        adj.configure(adj.get_value(), 0.0, adj.get_upper() + 400, 10.0, 100.0, 200.0)
        self.assertAlmostEqual(adj.get_upper() - adj.get_value(), anchor)

        # Jumping to the latest clears the pill.
        self.view._scroll_to_bottom()
        self.assertEqual(self.view._unseen, 0)
        self.assertFalse(self.view._unseen_lbl.get_visible())

    def test_own_messages_never_count_as_unseen(self):
        self._open()
        adj = self.view._thread_scroll.get_vadjustment()
        adj.configure(0.0, 0.0, 1000.0, 10.0, 100.0, 200.0)
        adj.set_value(300.0)
        self.client.pages["c1"].append(_msg("m3", "from my phone", is_mine=True))
        self.view._on_poll("c1", self.client.list_chat_messages_page("c1"), None)
        self.assertEqual(self.view._unseen, 0)

    def test_reaching_bottom_by_hand_clears_pill(self):
        self._open()
        self.view._set_unseen(3)
        adj = self.view._thread_scroll.get_vadjustment()
        adj.configure(0.0, 0.0, 1000.0, 10.0, 100.0, 200.0)
        adj.set_value(300.0)
        self.assertEqual(self.view._unseen, 3)  # still reading history
        adj.set_value(800.0)                    # scrolled down by hand
        self.assertEqual(self.view._unseen, 0)


@_skip
class TestIncomingGap(_Base):
    def test_page_newer_than_everything_held_replaces_thread(self):
        from cloudy.widgets.chat_view import ChatView

        cached = [_msg("m1", "a"), _msg("m2", "b")]
        page = [_msg("m7", "x"), _msg("m8", "y")]
        self.assertEqual([m["id"] for m in ChatView._merge_page(cached, page)],
                         ["m7", "m8"])
        # Overlap → normal merge keeps the older history.
        page2 = [_msg("m2", "b"), _msg("m3", "c")]
        self.assertEqual([m["id"] for m in ChatView._merge_page(cached, page2)],
                         ["m1", "m2", "m3"])

    def test_gap_resets_older_cursor(self):
        self.client.older["c1"] = ([_msg("m0", "old")], None)
        self._open()
        self.view._msg_next_token = "stale-cursor"
        self.client.pages["c1"] = [_msg("m8", "burst 1"), _msg("m9", "burst 2")]
        self.view._on_poll("c1", self.client.list_chat_messages_page("c1"), None)
        self.assertEqual(self._thread_ids(), ["m8", "m9"])
        self.assertEqual(self.view._msg_next_token, "older-token")


@_skip
class TestReceivedAttachments(_Base):
    def test_reference_file_chip_size_and_download(self):
        self._open([_msg("m1", "", attachments=[{
            "kind": "file", "name": "Q3 report.pdf", "ref": True,
            "url": "https://sp/Q3 report.pdf", "open_url": "https://sp/Q3 report.pdf",
            "content_type": "application/pdf"}])])
        _pump(300)
        chips = [w for w in _walk(self.view._thread)
                 if "cloudy-file-chip" in w.get_css_classes()]
        self.assertEqual(len(chips), 1)
        texts = _labels(chips[0])
        self.assertIn("Q3 report.pdf", texts)
        self.assertTrue(any("2.5" in t and "MB" in t for t in texts), texts)
        with unittest.mock.patch.object(self.view, "_save_bytes") as save:
            self.view._download_one(chips[0]._attachment)
            _pump(300)
        self.assertEqual(self.client.share_downloads, ["https://sp/Q3 report.pdf"])
        save.assert_called_once()
        self.assertEqual(save.call_args[0][1], "Q3 report.pdf")
        # Clicking the chip opens the SharePoint link in the browser.
        open_btn = next(w for w in _walk(chips[0]) if isinstance(w, Gtk.Button))
        open_btn.emit("clicked")
        self.assertIn("https://sp/Q3 report.pdf", self.app.opened_uris)

    def test_reference_image_previews_via_thumbnail(self):
        self._open([_msg("m1", "", attachments=[{
            "kind": "file", "name": "photo.jpg", "ref": True,
            "url": "https://sp/photo.jpg", "open_url": "https://sp/photo.jpg",
            "content_type": "image/jpeg"}])])
        _pump(400)
        self.assertEqual(self.client.share_thumbs, ["https://sp/photo.jpg"])
        self.assertNotIn("https://sp/photo.jpg", self.client.fetched)
        self.assertTrue([w for w in _walk(self.view._thread)
                         if isinstance(w, Gtk.Picture)])

    def test_code_snippet_and_card(self):
        url = "https://graph.microsoft.com/v1.0/chats/c1/messages/m1/hostedContents/h/$value"
        self.client.blobs[url] = b"def main():\n    return 42\n"
        self._open([_msg("m1", "", attachments=[
            {"kind": "code", "name": "Code snippet", "url": url,
             "language": "Python", "content_type": "x"},
            {"kind": "card", "name": "Build failed", "url": "",
             "content_type": "application/vnd.microsoft.card.adaptive",
             "card": {"title": "Build failed", "text": "main @ 4f2a",
                      "facts": [("Job", "lint")],
                      "buttons": [{"title": "View run", "url": "https://ci/1"}]}}])])
        _pump(400)
        texts = _labels(self.view._thread)
        self.assertIn("Python", texts)
        self.assertTrue(any("return 42" in t for t in texts))
        self.assertIn("Build failed", texts)
        self.assertIn("lint", texts)
        btn = next(w for w in _walk(self.view._thread)
                   if isinstance(w, Gtk.Button) and w.get_label() == "View run")
        btn.emit("clicked")
        self.assertIn("https://ci/1", self.app.opened_uris)
        # A card isn't a download target.
        msg = self.view._cached_messages("c1")[0]
        self.assertTrue(self.view._has_downloadable(msg))  # the snippet is
        self.assertFalse(self.view._has_downloadable(
            {"attachments": [msg["attachments"][1]]}))

    def test_animated_gif_cycles_frames(self):
        url = "https://media.giphy.com/x.gif"
        self.client.blobs[url] = _gif(4)
        self._open([_msg("m1", "", attachments=[
            {"kind": "image", "name": "GIF", "url": url, "content_type": "image/gif"}])])
        _pump(300)
        _texture, _data, frames = self.view._image_cache[url]
        self.assertEqual(len(frames), 4)
        pic = next(w for w in _walk(self.view._thread) if isinstance(w, Gtk.Picture))
        # The window is never shown (unmapped), so the animation idles — the
        # frames are decoded and ready; drive one step by hand.
        first = pic.get_paintable()
        pic.set_paintable(frames[1][0])
        self.assertIsNot(first, pic.get_paintable())

    def test_plain_text_urls_are_clickable(self):
        self._open([_msg("m1", "see https://example.com/a_b_c ok")])
        links = [w for w in _walk(self.view._thread) if isinstance(w, Gtk.Label)
                 and 'href="https://example.com/a_b_c"' in (w.get_label() or "")]
        self.assertTrue(links)

    def test_importance_flag(self):
        self._open([_msg("m1", "server down", importance="urgent")])
        self.assertIn("URGENT!", _labels(self.view._thread))


@_skip
class TestReactionParity(_Base):
    def _pill_buttons(self):
        return [w for w in _walk(self.view._thread)
                if isinstance(w, Gtk.Button)
                and "cloudy-reaction-btn" in w.get_css_classes()]

    def test_click_someone_elses_reaction_adds_mine(self):
        self._open([_msg("m1", "ship it", reactions=[
            {"emoji": "👍", "count": 1, "mine": False, "users": ["u1"]}])])
        pill = self._pill_buttons()[0]
        self.assertIn("Ann Peak", pill.get_tooltip_text())
        pill.emit("clicked")
        _pump(300)
        # Someone else's 👍 → SET mine (the old heuristic unset theirs → 404).
        self.assertEqual(self.client.reactions, [("c1", "m1", "👍")])
        self.assertEqual(self.client.unsets, [])
        label = next(w for w in _walk(self.view._thread) if isinstance(w, Gtk.Label)
                     and "cloudy-reaction" in w.get_css_classes())
        self.assertEqual(label.get_text(), "👍 2")
        self.assertIn("mine", label.get_css_classes())
        # Clicking again removes mine.
        self._pill_buttons()[0].emit("clicked")
        _pump(300)
        self.assertEqual(self.client.unsets, [("c1", "m1", "👍")])

    def test_quick_reactions_are_teams_set(self):
        from cloudy.widgets.chat_view import ChatView

        self.assertEqual(ChatView._QUICK_REACTIONS,
                         ("👍", "❤️", "😆", "😮", "😢", "😠"))

    def test_reaction_picker_is_full_emoji_chooser(self):
        self._open()
        pop = self.view._reaction_popover(self.view._cached_messages("c1")[0])
        self.assertIsInstance(pop, Gtk.EmojiChooser)
        pop.emit("emoji-picked", "🦄")
        _pump(300)
        self.assertEqual(self.client.reactions, [("c1", "m1", "🦄")])


@_skip
class TestReplyAndSendParity(_Base):
    def test_reply_is_a_real_message_reference(self):
        self._open([_msg("m1", "ship it?", from_id="u1")])
        self.view._set_reply(self.view._cached_messages("c1")[0])
        self.view._entry.set_text("yes")
        self.view._on_send()
        _pump(300)
        sent = self.client.html_sends[0]
        self.assertEqual(sent["reply_to"]["id"], "m1")
        self.assertEqual(sent["reply_to"]["from_id"], "u1")
        self.assertNotIn("ship it?", sent["html"])  # no pasted text quote
        # The echo shows the quote straight away.
        self.assertTrue([w for w in _walk(self.view._optimistic["widget"])
                         if "cloudy-reply-quote" in w.get_css_classes()])

    def test_refused_reply_reference_falls_back_to_blockquote(self):
        self._open([_msg("m1", "ship it?")])
        self.client.fail_reply = True
        self.view._set_reply(self.view._cached_messages("c1")[0])
        self.view._entry.set_text("yes")
        self.view._on_send()
        _pump(300)
        self.assertEqual(len(self.client.html_sends), 1)
        self.assertIn("<blockquote>", self.client.html_sends[0]["html"])
        self.assertEqual(self.view._failed_bubbles, [])

    def test_gif_staged_as_file_keeps_animation(self):
        self._open()
        self.view._stage_bytes(_gif(3), "image/gif", "party.gif")
        self.assertEqual(self.view._pending[0]["kind"], "file")
        self.view._on_send()
        _pump(300)
        self.assertEqual(self.client.uploads, [("c1", "party.gif")])
        self.assertIsNone(self.client.html_sends[0]["images"])

    def test_large_file_staged_by_path_and_streamed(self):
        self._open()
        with tempfile.NamedTemporaryFile(suffix=".iso", delete=False) as fh:
            fh.write(b"\0" * 1024)
        self.addCleanup(os.unlink, fh.name)
        self.view._stage_path(fh.name, 9 * 1024 ** 3, "application/x-iso9660-image",
                              "disk.iso")
        self.view._on_send()
        bubble = self.view._optimistic["widget"]
        self.assertIsNotNone(getattr(bubble, "_progress_lbl", None))
        _pump(300)
        self.assertEqual(self.client.upload_sources, [fh.name])  # a path, not bytes
        self.assertFalse(bubble._progress_lbl.get_visible())  # done → hidden

    def test_drop_files_stages_them(self):
        self._open()
        paths = []
        for name, data in (("notes.txt", b"hello"), ("deck.pdf", b"%PDF-1.4")):
            d = tempfile.mkdtemp()
            p = os.path.join(d, name)
            with open(p, "wb") as fh:
                fh.write(data)
            paths.append(p)
        flist = Gdk.FileList.new_from_array([Gio.File.new_for_path(p) for p in paths])
        self.assertTrue(self.view._on_drop(None, flist, 0, 0))
        _pump(400)
        self.assertEqual(sorted(e["name"] for e in self.view._pending),
                         ["deck.pdf", "notes.txt"])
        self.assertTrue(all(e["kind"] == "file" for e in self.view._pending))

    def test_folder_drop_is_refused_with_a_toast(self):
        self._open()
        flist = Gdk.FileList.new_from_array([Gio.File.new_for_path(tempfile.mkdtemp())])
        self.view._on_drop(None, flist, 0, 0)
        _pump(300)
        self.assertEqual(self.view._pending, [])
        self.assertTrue(any("folder" in t for t in self.window.toasts))

    def test_inline_image_budget_overflows_to_files(self):
        from cloudy.widgets.chat_view import ChatView

        big = b"x" * 1_500_000
        inline, overflow = ChatView._split_inline_images(
            [(big, "image/png"), (big, "image/png"), (b"s", "image/png")])
        self.assertEqual(len(inline), 2)  # 1.5 MB + tiny fit; second big spills
        self.assertEqual([o[2] for o in overflow], ["image-2.png"])

    def test_rich_edit_keeps_formatting(self):
        self._open([_msg("m1", "old", is_mine=True, markup="<b>old</b>")])
        self.view._start_edit(self.view._cached_messages("c1")[0])
        self.assertEqual(self.view._entry.get_text(), "**old**")
        self.view._entry.set_text("**new** text")
        self.view._on_send()
        _pump(300)
        self.assertIn("<b>new</b>", self.client.html_edits[0])


@_skip
class TestMarkdownParity(unittest.TestCase):
    def setUp(self):
        from cloudy.widgets.chat_view import ChatView

        self.cv = ChatView

    def test_code_strike_and_links(self):
        html_out, _m = self.cv._compose_html(
            "run `make_test` then ~~skip~~ see https://x.io/a_b_c", [])
        self.assertIn("<code>make_test</code>", html_out)
        self.assertIn("<s>skip</s>", html_out)
        self.assertIn('<a href="https://x.io/a_b_c">https://x.io/a_b_c</a>', html_out)
        self.assertNotIn("<i>", html_out)  # underscores in code/URL stay literal

    def test_code_block_keeps_newlines(self):
        html_out, _m = self.cv._compose_html("```\na = 1\nb = 2\n```", [])
        self.assertIn("<pre><code>a = 1\nb = 2</code></pre>", html_out)

    def test_detection(self):
        self.assertTrue(self.cv._has_markdown("use `x`"))
        self.assertTrue(self.cv._has_markdown("~~no~~"))
        self.assertFalse(self.cv._has_markdown("a ~ b"))

    def test_markup_round_trip(self):
        self.assertEqual(self.cv._markup_to_markdown("<b>a</b> <i>b</i> <tt>c</tt>"),
                         "**a** _b_ `c`")


@_skip
class TestChatManagementParity(_Base):
    def test_pins_bar_and_pin_action(self):
        self.client.pins["c1"] = [{"pin_id": "p1", "message": _msg("m1", "agenda")}]
        self._open()
        self.assertTrue(self.view._pin_bar.get_visible())
        self.assertIn("agenda", self.view._pin_lbl.get_text())
        m2 = self.view._cached_messages("c1")[1]
        self.view._pin_message(m2)
        _pump(300)
        self.assertEqual(self.client.pinned, [("c1", "m2")])
        self.assertIn("+1 more", self.view._pin_lbl.get_text())
        self.view._unpin(self.view._pinned_entry("m1"))
        _pump(300)
        self.assertNotIn("+1 more", self.view._pin_lbl.get_text())

    def test_hide_chat_closes_and_drops_it(self):
        self._open()
        self.view._chat_membership_action("hide")
        _pump(300)
        self.assertEqual(self.client.hidden, ["c1"])
        self.assertIsNone(self.view._chat_id)
        self.assertNotIn("c1", [c["id"] for c in self.view._all_chats])
        self.assertFalse(self.view._entry.get_sensitive())

    def test_meeting_chat_offers_join(self):
        self._open(chat=_chat("c1", "Standup", kind="meeting",
                              join_url="https://teams/join/1"))
        self.assertTrue(self.view._join_btn.get_visible())
        self.view._join_meeting()
        self.assertIn("https://teams/join/1", self.app.opened_uris)

    def test_forward_body_carries_file_links(self):
        from cloudy.widgets.chat_view import ChatView

        body = ChatView._forward_body([_msg("m1", "see attached", attachments=[
            {"kind": "file", "name": "a.pdf", "open_url": "https://sp/a.pdf",
             "url": "https://sp/a.pdf"}])])
        self.assertEqual(body, "see attached\na.pdf: https://sp/a.pdf")


if __name__ == "__main__":
    unittest.main()
