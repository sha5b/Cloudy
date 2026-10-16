# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei

import unittest

import gi_setup  # pins GI versions; exposes AVAILABLE

if gi_setup.AVAILABLE:
    from cloudy.widgets.message_view import (
        _block_remote_images,
        _has_remote_images,
        _resolve_cids,
        _to_text,
        _wrap_html,
    )

_skip = unittest.skipUnless(gi_setup.AVAILABLE,
                            "GTK/Adw typelibs unavailable (headless build)")


@_skip
class TestToText(unittest.TestCase):
    def test_html_to_text(self):
        text = _to_text("<p>Hello<br/>world</p>")
        self.assertIn("Hello", text)
        self.assertIn("world", text)

    def test_plain_passthrough(self):
        self.assertEqual(_to_text("plain text"), "plain text")


@_skip
class TestResolveCids(unittest.TestCase):
    def test_inline_image_replaced_with_data_uri(self):
        inline = [{"content_id": "img1", "content_bytes": "YWJj",
                   "content_type": "image/png"}]
        out = _resolve_cids('<img src="cid:img1">', inline)
        self.assertIn("data:image/png;base64,YWJj", out)

    def test_missing_attachment_keeps_original(self):
        out = _resolve_cids('<img src="cid:missing">', [])
        self.assertIn('src="cid:missing"', out)

    def test_unquoted_and_single_quoted_cid_resolved(self):
        inline = [{"content_id": "<a1>", "content_bytes": "YWJj",
                   "content_type": "image/png"}]
        self.assertIn("data:image/png;base64,YWJj",
                      _resolve_cids("<img src=cid:a1 width=3>", inline))
        self.assertIn("data:image/png;base64,YWJj",
                      _resolve_cids("<img src='cid:a1'>", inline))

    def test_unresolved_cid_img_stripped_whole(self):
        # ">" inside a quoted attribute must not end the tag early (the old
        # regex left 'y" src="cid:q">' behind as visible text).
        out = _wrap_html('a<img alt="x>y" src="cid:q" width=3>b', True)
        self.assertIn("<body>ab</body>", out)
        out = _wrap_html("a<img src=cid:q>b", True)
        self.assertIn("<body>ab</body>", out)

    def test_data_src_not_treated_as_cid(self):
        out = _wrap_html('<img data-src="cid:q" src="data:x">', True)
        self.assertIn("<img", out)


@_skip
class TestBlockRemoteImages(unittest.TestCase):
    def test_http_image_blocked(self):
        body = '<img src="http://evil.com/track.png">'
        out = _block_remote_images(body)
        self.assertNotIn("http://evil.com/track.png", out)
        self.assertIn("<img", out)
        self.assertIn('data-cloudy-blocked="1"', out)
        self.assertIn("data:image/gif;base64,", out)  # transparent placeholder

    def test_https_image_blocked(self):
        body = "<img src='https://example.com/pic.jpg' width='10'>"
        out = _block_remote_images(body)
        self.assertNotIn("https://example.com/pic.jpg", out)
        self.assertIn('data-cloudy-blocked="1"', out)
        self.assertIn("width='10'", out)  # other attributes survive intact

    def test_cid_untouched(self):
        body = '<img src="cid:img1">'
        self.assertEqual(_block_remote_images(body), body)

    def test_data_uri_unchanged(self):
        body = '<img src="data:image/png;base64,abc">'
        out = _block_remote_images(body)
        self.assertIn("data:image/png;base64,abc", out)
        self.assertNotIn("data-cloudy-blocked", out)

    def test_already_blocked_tag_left_alone(self):
        body = '<img src="http://e.com/a.png" data-cloudy-blocked="1">'
        self.assertEqual(_block_remote_images(body), body)

    def test_idempotent(self):
        once = _block_remote_images('<img src="http://e.com/a.png" width="4">')
        self.assertEqual(_block_remote_images(once), once)

    def test_data_src_attribute_not_touched(self):
        body = '<img data-src="http://e.com/lazy.png" src="data:image/png;base64,aa">'
        out = _block_remote_images(body)
        self.assertIn("http://e.com/lazy.png", out)  # not a live src

    def test_background_image_blocked(self):
        body = '<div style="background-image: url(http://x.com/bg.png)">x</div>'
        out = _block_remote_images(body)
        self.assertNotIn("http://x.com/bg.png", out)


@_skip
class TestRemoteImageOptIn(unittest.TestCase):
    """The un-block path: the same body rendered with load_remote=True."""

    BODY = '<p>hi</p><img src="https://example.com/pic.jpg">'

    def test_blocked_by_default(self):
        doc = _wrap_html(self.BODY, True)
        self.assertNotIn("https://example.com/pic.jpg", doc)
        self.assertIn('data-cloudy-blocked="1"', doc)

    def test_load_remote_keeps_images(self):
        doc = _wrap_html(self.BODY, True, load_remote=True)
        self.assertIn("https://example.com/pic.jpg", doc)
        self.assertNotIn("data-cloudy-blocked", doc)

    def test_has_remote_images(self):
        self.assertTrue(_has_remote_images(self.BODY))
        self.assertTrue(
            _has_remote_images('<div style="background: url(https://x/b.png)">'))
        self.assertFalse(_has_remote_images('<img src="cid:pic">'))
        self.assertFalse(_has_remote_images("plain text"))


@_skip
class TestLoadImagesBanner(unittest.TestCase):
    """The reader banner: shown only when remote images were neutralized."""

    def setUp(self):
        from gi.repository import Gtk

        Gtk.init_check()

    def _walk(self, widget):
        yield widget
        child = widget.get_first_child()
        while child is not None:
            yield from self._walk(child)
            child = child.get_next_sibling()

    def _banners(self, content):
        from gi.repository import Adw

        return [w for w in self._walk(content) if isinstance(w, Adw.Banner)]

    def test_banner_offered_and_load_re_renders(self):
        from cloudy.widgets.message_view import build_message_content

        msg = {"subject": "pics", "from": "a@b.c",
               "received": "2026-08-27T09:00:00Z",
               "body": '<p>see</p><img src="https://x.com/pic.png">',
               "body_html": True}
        content = build_message_content(msg)
        banners = self._banners(content)
        self.assertEqual(len(banners), 1)
        self.assertTrue(banners[0].get_revealed())
        banners[0].emit("button-clicked")
        self.assertFalse(banners[0].get_revealed())  # per-message, one-shot

    def test_no_banner_without_remote_images(self):
        from cloudy.widgets.message_view import build_message_content

        msg = {"subject": "plain", "from": "a@b.c",
               "received": "2026-08-27T09:00:00Z",
               "body": "<p>hello</p>", "body_html": True}
        content = build_message_content(msg)
        self.assertEqual(self._banners(content), [])


@_skip
class TestContentSecurityPolicy(unittest.TestCase):
    def test_blocked_by_default(self):
        out = _wrap_html("<img src=https://t.example/p.gif>", True)
        self.assertIn("Content-Security-Policy", out)
        self.assertIn("default-src 'none'", out)
        self.assertNotIn("https:", out.split("<body>")[0])

    def test_opt_in_allows_remote_images(self):
        out = _wrap_html('<img src="https://example.com/a.png">', True,
                         load_remote=True)
        head = out.split("<body>")[0]
        self.assertIn("img-src data: cid: http: https:", head)



def _eml() -> bytes:
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "Ann <ann@x.com>"
    msg["To"] = "me@x.com"
    msg["Subject"] = "Attached mail"
    msg["Date"] = "Mon, 12 Oct 2026 09:00:00 +0000"
    msg.set_content("plain")
    msg.add_alternative('<p>Hi <img src="cid:pic1"></p>', subtype="html")
    msg.get_payload()[-1].add_related(b"PNGDATA", "image", "png", cid="<pic1>")
    msg.add_attachment(b"%PDF", maintype="application", subtype="pdf",
                       filename="doc.pdf")
    return msg.as_bytes()


@_skip
class TestParseEml(unittest.TestCase):
    def test_eml_normalized_like_a_fetched_message(self):
        from cloudy.widgets.message_view import parse_eml

        msg = parse_eml(_eml())
        self.assertEqual(msg["subject"], "Attached mail")
        self.assertTrue(msg["body_html"])
        self.assertIn("Hi", msg["body"])
        self.assertEqual([i["content_id"] for i in msg["inline_images"]], ["pic1"])
        self.assertEqual([(a["name"], a["data"]) for a in msg["attachments"]],
                         [("doc.pdf", b"%PDF")])
        self.assertTrue(msg["received"].startswith("2026-10-12T09:00"))

    def test_garbage_does_not_raise(self):
        from cloudy.widgets.message_view import parse_eml

        self.assertEqual(parse_eml(b"")["subject"], "(no subject)")


@_skip
class TestReaderBuild(unittest.TestCase):
    def setUp(self):
        from gi.repository import Gtk

        Gtk.init_check()

    def test_pills_attachments_conversation_slot(self):
        from gi.repository import Gtk
        from cloudy.widgets.message_view import build_message_content

        saved = []
        conv = Gtk.Box()
        content = build_message_content(
            {"subject": "S", "from": "Ann <ann@x.com>", "body": "hi",
             "important": True, "starred": True, "categories": ["Red"],
             "attachments": [{"id": "1", "name": "a.pdf", "size": 2048},
                             {"id": "2", "name": "b.png",
                              "content_type": "image/png"}]},
            on_open_attachment=lambda a: None,
            on_save_attachment=saved.append,
            on_save_all=lambda atts: saved.append(len(atts)),
            conversation=conv)
        self.assertIs(conv.get_parent(), content)

        def labels(widget, out):
            if isinstance(widget, Gtk.Label):
                out.append(widget.get_label())
            child = widget.get_first_child()
            while child is not None:
                labels(child, out)
                child = child.get_next_sibling()
            return out

        texts = labels(content, [])
        for want in ("High importance", "Flagged", "Red", "a.pdf", "2.0\xa0kB",
                     "Save All…"):
            self.assertIn(want, texts)

    def test_message_window_renders_a_parsed_eml(self):
        from cloudy.widgets.message_view import parse_eml
        from cloudy.widgets.message_window import MessageWindow

        class Parent:
            def get_application(self):
                return None

        win = MessageWindow(Parent(), None, None, message=parse_eml(_eml()))
        self.assertEqual(win.get_title(), "Attached mail")
        win.destroy()


@_skip
class TestRichEditorHtml(unittest.TestCase):
    def setUp(self):
        from gi.repository import Gtk

        Gtk.init_check()

    def _png(self):
        import io

        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (4, 4), "red").save(buf, "PNG")
        return buf.getvalue()

    def test_resumed_draft_html_round_trips(self):
        import base64

        from cloudy.widgets.rich_editor import RichTextEditor

        ed = RichTextEditor()
        ed.set_html('<p>Hi <b>bold</b> <a href="https://x.y">l</a></p>'
                    '<ul><li>one</li></ul><div><img src="cid:a1"></div>'
                    '<style>p{}</style>',
                    [{"content_id": "<a1>", "content_type": "image/png",
                      "content_bytes": base64.b64encode(self._png()).decode()}])
        self.assertEqual(ed.get_plain_text(), "Hi bold l\n• one\n")
        html, inline = ed.get_html()
        self.assertIn("<b>bold</b>", html)
        self.assertIn('<a href="https://x.y">l</a>', html)
        self.assertIn("<ul><li>one</li></ul>", html)
        self.assertEqual(len(inline), 1)
        # Content-addressed cid + matching file name (draft attachment sync).
        cid = inline[0]["content_id"]
        self.assertIn(f'src="cid:{cid}"', html)
        self.assertEqual(inline[0]["name"], cid.split("@")[0] + ".png")


@_skip
class TestAttachmentNames(unittest.TestCase):
    def test_sender_controlled_names_are_sanitized(self):
        from cloudy.widgets.attachments import safe_filename

        self.assertEqual(safe_filename("../../etc/passwd"), "passwd")
        self.assertEqual(safe_filename("a\\b\x00.txt"), "b.txt")
        self.assertEqual(safe_filename(".."), "attachment")

    def test_runnable_types_are_never_launched(self):
        from cloudy.widgets.attachments import _is_unsafe

        for name in ("evil.desktop", "x.sh", "Setup.EXE", "a.AppImage"):
            self.assertTrue(_is_unsafe(name, ""), name)
        self.assertTrue(_is_unsafe("noext", "application/x-executable"))
        self.assertFalse(_is_unsafe("report.pdf", "application/pdf"))


if __name__ == "__main__":
    unittest.main()
