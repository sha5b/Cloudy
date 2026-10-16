# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Chat-domain client contracts: Graph message ordering and the Google stubs
the chat view calls with the Graph signatures."""

import base64
import json
import os
import tempfile
import unittest
import unittest.mock

try:
    from cloudy.modules.microsoft365.graph import GraphClient
    from cloudy.modules.microsoft365.graph_chat import (
        GraphError,
        _share_id,
        card_summary,
        chat_attachment_rows,
    )
    _GRAPH = True
except ImportError:  # msal missing in a minimal build chroot
    _GRAPH = False

from cloudy.modules.gmail.google_client import GoogleClient, GoogleError


def _gmsg(mid, created, modified=None):
    return {"id": mid, "messageType": "message", "createdDateTime": created,
            "lastModifiedDateTime": modified or created,
            "from": {"user": {"id": "u1", "displayName": "Ann"}},
            "body": {"contentType": "text", "content": mid}}


@unittest.skipUnless(_GRAPH, "msal not installed (graph import unavailable)")
class TestGraphChatMessagesPage(unittest.TestCase):
    def _client(self, payload):
        client = GraphClient.__new__(GraphClient)
        client.urls = []

        def fake_get(url, _scopes):
            client.urls.append(url)
            return payload

        client._get = fake_get
        client._me_id = lambda: "me"
        return client

    def test_orders_by_creation_not_modification(self):
        # Graph's default ordering is lastModifiedDateTime desc: a reaction on
        # an old message (m1) puts it first, ahead of genuinely newer ones.
        payload = {"value": [
            _gmsg("m1", "2026-08-20T09:00:00Z", "2026-08-21T12:00:00Z"),
            _gmsg("m3", "2026-08-21T11:00:00Z"),
            _gmsg("m2", "2026-08-21T10:00:00Z"),
        ]}
        client = self._client(payload)
        rows, _token = client.list_chat_messages_page("19:abc@thread.v2")
        self.assertIn("$orderby=createdDateTime%20desc", client.urls[0])
        self.assertNotIn(" ", client.urls[0])  # urllib rejects raw spaces
        self.assertEqual([r["id"] for r in rows], ["m1", "m2", "m3"])

    def test_next_link_used_verbatim(self):
        client = self._client({"value": [], "@odata.nextLink": "https://next"})
        _rows, token = client.list_chat_messages_page("c1", page_token="https://p2")
        self.assertEqual(client.urls, ["https://p2"])
        self.assertEqual(token, "https://next")


class TestGoogleChatStubs(unittest.TestCase):
    """The view calls these with the Graph signatures; anything but a clean
    GoogleError surfaced as a raw AttributeError/TypeError toast."""

    def setUp(self):
        self.client = GoogleClient.__new__(GoogleClient)

    def test_send_chat_html_accepts_file_attachments(self):
        with self.assertRaises(GoogleError):
            self.client.send_chat_html("spaces/A", "<div>x</div>", [], None, [])

    def test_upload_chat_file_unsupported(self):
        with self.assertRaises(GoogleError):
            self.client.upload_chat_file("a.pdf", b"x", "application/pdf",
                                         chat_id="spaces/A")

    def test_unset_reaction_unsupported(self):
        with self.assertRaises(GoogleError):
            self.client.unset_reaction("spaces/A", "spaces/A/messages/1", "👍")


def _graph_client():
    client = GraphClient.__new__(GraphClient)
    client.posts, client.puts, client.chunks = [], [], []
    client._me_id = lambda: "me"
    client._tenant_id = lambda: "tid"
    return client


@unittest.skipUnless(_GRAPH, "msal not installed (graph import unavailable)")
class TestChatAttachmentRows(unittest.TestCase):
    def test_reference_file_becomes_openable_downloadable_chip(self):
        rows = chat_attachment_rows({"attachments": [{
            "id": "a1", "contentType": "reference", "name": "Q3 report.pdf",
            "contentUrl": "https://corp-my.sharepoint.com/personal/x/Q3%20report.pdf"}]})
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["kind"], "file")
        self.assertTrue(row["ref"])
        self.assertEqual(row["content_type"], "application/pdf")
        self.assertEqual(row["open_url"], row["url"])

    def test_reference_image_keeps_image_mime(self):
        rows = chat_attachment_rows({"attachments": [{
            "contentType": "reference", "name": "photo.JPG",
            "contentUrl": "https://corp.sharepoint.com/p.jpg"}]})
        self.assertEqual(rows[0]["content_type"], "image/jpeg")

    def test_reply_and_forward_references_are_not_files(self):
        rows = chat_attachment_rows({"attachments": [
            {"contentType": "messageReference", "id": "1", "content": "{}"},
            {"contentType": "forwardedMessageReference", "id": "2", "content": "{}"}]})
        self.assertEqual(rows, [])

    def test_contentless_unknown_attachment_dropped(self):
        rows = chat_attachment_rows({"attachments": [
            {"contentType": "application/vnd.microsoft.teams.messaging-x"}]})
        self.assertEqual(rows, [])

    def test_code_snippet(self):
        rows = chat_attachment_rows({"attachments": [{
            "contentType": "application/vnd.microsoft.card.codesnippet",
            "content": json.dumps({
                "language": "Python",
                "codeSnippetUrl": "https://graph.microsoft.com/v1.0/x/$value"})}]})
        self.assertEqual(rows[0]["kind"], "code")
        self.assertEqual(rows[0]["language"], "Python")
        self.assertTrue(rows[0]["url"].endswith("$value"))

    def test_adaptive_card_readable_fallback(self):
        card = {"type": "AdaptiveCard", "body": [
            {"type": "TextBlock", "text": "**Build failed**"},
            {"type": "Container", "items": [
                {"type": "TextBlock", "text": "main @ 4f2a"},
                {"type": "FactSet", "facts": [{"title": "Job", "value": "lint"}]}]}],
            "actions": [{"type": "Action.OpenUrl", "title": "View run",
                         "url": "https://ci.example/run/1"},
                        {"type": "Action.Submit", "title": "Retry"}]}
        rows = chat_attachment_rows({"attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": json.dumps(card)}]})
        c = rows[0]["card"]
        self.assertEqual(rows[0]["kind"], "card")
        self.assertEqual(c["title"], "Build failed")
        self.assertIn("main @ 4f2a", c["text"])
        self.assertEqual(c["facts"], [("Job", "lint")])
        # Only open-URL actions survive — bot submits can't be driven here.
        self.assertEqual(c["buttons"], [{"title": "View run",
                                         "url": "https://ci.example/run/1"}])

    def test_hero_card(self):
        c = card_summary("application/vnd.microsoft.card.hero", {
            "title": "Lunch?", "subtitle": "Friday", "text": "Pizza",
            "buttons": [{"type": "openUrl", "title": "Vote", "value": "https://v"}]})
        self.assertEqual(c["title"], "Lunch?")
        self.assertEqual(c["text"], "Friday\nPizza")
        self.assertEqual(c["buttons"][0]["url"], "https://v")

    def test_empty_card_dropped(self):
        self.assertIsNone(card_summary("application/vnd.microsoft.card.adaptive", "{}"))


@unittest.skipUnless(_GRAPH, "msal not installed (graph import unavailable)")
class TestChatMessageRow(unittest.TestCase):
    def _row(self, content, **extra):
        m = {"id": "m1", "messageType": "message", "chatId": "19:c",
             "createdDateTime": "2026-08-20T10:00:00Z",
             "from": {"user": {"id": "u1", "displayName": "Ann"}},
             "body": {"contentType": "html", "content": content}}
        m.update(extra)
        return GraphClient._chat_message_row(m, "me", "19:c")

    def test_teams_emoji_images_become_text_not_thumbnails(self):
        row = self._row(
            'ok <img alt="😄" itemtype="http://schema.skype.com/Emoji" '
            'src="https://statics.teams.cdn.office.net/smile.png"> '
            '<emoji id="like" alt="👍" title="Like"></emoji>')
        self.assertEqual(row["attachments"], [])
        self.assertIn("😄", row["text"])
        self.assertIn("👍", row["text"])

    def test_giphy_is_a_gif_image(self):
        row = self._row('<img itemtype="http://schema.skype.com/Giphy" '
                        'src="https://media4.giphy.com/media/x/giphy.gif">')
        self.assertEqual(row["attachments"][0]["content_type"], "image/gif")
        self.assertEqual(row["attachments"][0]["kind"], "image")

    def test_hosted_image_url_resolved(self):
        row = self._row('<img src="../hostedContents/abc/$value">')
        self.assertEqual(
            row["attachments"][0]["url"],
            "https://graph.microsoft.com/v1.0/chats/19:c/messages/m1"
            "/hostedContents/abc/$value")

    def test_reactions_know_mine_and_who(self):
        row = self._row("hi", reactions=[
            {"reactionType": "like", "user": {"user": {"id": "me"}}},
            {"reactionType": "like", "user": {"user": {"id": "u2"}}},
            {"reactionType": "💯", "user": {"user": {"id": "u3"}}}])
        by = {r["emoji"]: r for r in row["reactions"]}
        self.assertEqual(by["👍"]["count"], 2)
        self.assertTrue(by["👍"]["mine"])
        self.assertEqual(by["👍"]["users"], ["u2"])  # ours is "mine", not listed
        self.assertFalse(by["💯"]["mine"])

    def test_importance_and_sender_id(self):
        row = self._row("x", importance="urgent")
        self.assertEqual(row["importance"], "urgent")
        self.assertEqual(row["from_id"], "u1")


@unittest.skipUnless(_GRAPH, "msal not installed (graph import unavailable)")
class TestChatSendAndUpload(unittest.TestCase):
    def test_reply_sent_as_message_reference(self):
        client = _graph_client()
        client._post = lambda path, body, _s: client.posts.append((path, body)) or {"id": "n"}
        client.send_chat_html(
            "19:c", "<div>yes</div>", None, None,
            [{"id": "guid-1", "name": "a.pdf", "contentUrl": "https://sp/a.pdf"}],
            reply_to={"id": "1747", "text": "Ship it?", "from": "Ann",
                      "from_id": "u1"})
        _path, body = client.posts[0]
        html_body = body["body"]["content"]
        self.assertTrue(html_body.startswith('<attachment id="1747"></attachment>'))
        self.assertIn('<attachment id="guid-1"></attachment>', html_body)
        ref, file_att = body["attachments"]
        self.assertEqual(ref["contentType"], "messageReference")
        content = json.loads(ref["content"])
        self.assertEqual(content["messageId"], "1747")
        self.assertEqual(content["messageSender"]["user"]["id"], "u1")
        self.assertEqual(file_att["contentType"], "reference")

    def test_small_file_single_put_with_safe_name(self):
        client = _graph_client()
        client._put_bytes = lambda path, data, ct, _s: (
            client.puts.append((path, data)) or
            {"id": "i1", "name": "a_b.txt", "webUrl": "https://sp/a_b.txt",
             "eTag": '"{0A1B2C3D-1111-2222-3333-444455556666},1"'})
        seen = []
        att = client.upload_chat_file("a:b.txt", b"hello", "text/plain",
                                      progress=lambda s, t: seen.append((s, t)))
        self.assertIn("/a_b.txt:/content", client.puts[0][0])
        self.assertEqual(att["id"], "0A1B2C3D-1111-2222-3333-444455556666")
        self.assertEqual(seen, [(5, 5)])

    def test_large_file_streams_through_upload_session(self):
        client = _graph_client()
        client._CHAT_UPLOAD_CHUNK = 4
        client._SIMPLE_UPLOAD_MAX = 6
        client._post = lambda path, body, _s: (
            client.posts.append((path, body)) or {"uploadUrl": "https://up/1"})
        total = 10

        def put_chunk(url, part, start, size):
            client.chunks.append((start, part))
            done = start + len(part) == size
            return {"id": "i9", "name": "big.bin", "webUrl": "https://sp/big"} \
                if done else {"expectedRanges": [f"{start + len(part)}-"]}

        client._put_chunk = put_chunk
        with tempfile.NamedTemporaryFile(delete=False) as fh:
            fh.write(b"0123456789")
        self.addCleanup(os.unlink, fh.name)
        seen = []
        att = client.upload_chat_file("big.bin", fh.name,
                                      progress=lambda s, t: seen.append(s))
        self.assertTrue(client.posts[0][0].endswith("/big.bin:/createUploadSession"))
        self.assertEqual([c[0] for c in client.chunks], [0, 4, 8])
        self.assertEqual(b"".join(c[1] for c in client.chunks), b"0123456789")
        self.assertEqual(seen, [4, 8, total])
        self.assertEqual(att["contentUrl"], "https://sp/big")

    def test_grant_falls_back_to_per_member_invites(self):
        client = _graph_client()
        client.list_chat_members = lambda _c: [
            {"id": "me", "email": "me@corp"}, {"id": "u1", "email": "a@corp"},
            {"id": "u2", "email": "guest@ext"}]

        def post(path, body, _s):
            client.posts.append((path, body))
            if path.endswith("/invite") and len(body["recipients"]) > 1:
                raise GraphError("Graph 400: one recipient can't be shared with")
            return {}

        client._post = post
        client._grant_chat_file_access("item1", "19:c")
        invites = [b["recipients"] for p, b in client.posts if p.endswith("/invite")]
        self.assertEqual(invites[0], [{"email": "a@corp"}, {"email": "guest@ext"}])
        self.assertEqual(invites[1:], [[{"email": "a@corp"}], [{"email": "guest@ext"}]])
        self.assertFalse(any(p.endswith("/createLink") for p, _b in client.posts))

    def test_share_id_is_unpadded_base64url(self):
        url = "https://corp-my.sharepoint.com/personal/x/Doc?a=1&b=2"
        sid = _share_id(url)
        self.assertTrue(sid.startswith("u!"))
        self.assertNotIn("=", sid)
        pad = "=" * (-len(sid[2:]) % 4)
        self.assertEqual(base64.urlsafe_b64decode(sid[2:] + pad).decode(), url)

    def test_reference_download_goes_through_shares(self):
        client = _graph_client()
        calls = []
        client.fetch_bytes = lambda url, scopes=None: calls.append(url) or b"x"
        client.download_chat_file("https://sp/a.pdf")
        self.assertTrue(calls[0].startswith(
            "https://graph.microsoft.com/v1.0/shares/u!"))
        self.assertTrue(calls[0].endswith("/driveItem/content"))

    def test_rich_edit_keeps_html(self):
        client = _graph_client()
        sent = []
        client._patch = lambda path, body, _s: sent.append(body)
        client.edit_chat_message("19:c", "m1", "**x**", content_html="<div><b>x</b></div>")
        self.assertEqual(sent[0]["body"]["contentType"], "html")
        client.edit_chat_message("19:c", "m1", "plain")
        self.assertEqual(sent[1]["body"], {"contentType": "text", "content": "plain"})


class TestGoogleChatAttachments(unittest.TestCase):
    def test_uploaded_media_downloads_via_api(self):
        row = GoogleClient._chat_attachment_row({
            "contentName": "a.png", "contentType": "image/png",
            "downloadUri": "https://chat.google.com/api/get_attachment_url?x",
            "attachmentDataRef": {"resourceName": "spaces/A/attachments/B"}})
        self.assertEqual(row["kind"], "image")
        self.assertEqual(
            row["url"],
            "https://chat.googleapis.com/v1/media/spaces/A/attachments/B?alt=media")

    def test_drive_file_opens_in_browser(self):
        row = GoogleClient._chat_attachment_row({
            "contentName": "Plan", "contentType": "application/vnd.google-apps.document",
            "driveDataRef": {"driveFileId": "F1"}})
        self.assertEqual(row["url"], "")
        self.assertEqual(row["open_url"], "https://drive.google.com/open?id=F1")

    def test_token_only_sent_to_google_api_hosts(self):
        client = GoogleClient.__new__(GoogleClient)
        client._token_provider = lambda _s: "tok"
        seen = []

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"img"

        def fake_open(req, timeout=30):
            seen.append((req.full_url, req.get_header("Authorization")))
            return _Resp()

        with unittest.mock.patch("urllib.request.urlopen", fake_open):
            client.fetch_bytes("https://lh3.googleusercontent.com/thumb")
            client.fetch_bytes("https://chat.googleapis.com/v1/media/x?alt=media")
        self.assertIsNone(seen[0][1])
        self.assertEqual(seen[1][1], "Bearer tok")


if __name__ == "__main__":
    unittest.main()
