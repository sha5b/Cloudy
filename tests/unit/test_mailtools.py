# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Pure mail helpers (core.mailtools): List-Unsubscribe, threading, sort
params, one-click POST shape, view-prefs persistence."""

import os
import tempfile
import unittest
import urllib.parse

from cloudy.core.mailtools import (
    graph_list_query,
    group_threads,
    header_value,
    load_mail_view_prefs,
    mailto_parts,
    one_click_unsubscribe,
    parse_list_unsubscribe,
    store_mail_view_prefs,
)


class TestListUnsubscribe(unittest.TestCase):
    def test_mailto_and_https_with_one_click(self):
        info = parse_list_unsubscribe(
            "<mailto:leave@list.example?subject=unsub>, "
            "<https://list.example/u/123>",
            "List-Unsubscribe=One-Click")
        self.assertEqual(info, {"mailto": "mailto:leave@list.example?subject=unsub",
                                "https": "https://list.example/u/123",
                                "one_click": True})

    def test_one_click_needs_the_post_header_and_https(self):
        self.assertFalse(parse_list_unsubscribe(
            "<https://l.example/u>")["one_click"])
        info = parse_list_unsubscribe("<mailto:x@l.example>",
                                      "List-Unsubscribe=One-Click")
        self.assertFalse(info["one_click"])

    def test_plain_http_and_garbage_ignored(self):
        self.assertIsNone(parse_list_unsubscribe("<http://l.example/u>"))
        self.assertIsNone(parse_list_unsubscribe(""))
        self.assertIsNone(parse_list_unsubscribe("not a uri"))

    def test_header_value_from_graph_list_or_dict(self):
        hdrs = [{"name": "List-Unsubscribe", "value": "<mailto:a@b>"}]
        self.assertEqual(header_value(hdrs, "list-unsubscribe"), "<mailto:a@b>")
        self.assertEqual(header_value({"LIST-UNSUBSCRIBE": "v"},
                                      "List-Unsubscribe"), "v")
        self.assertEqual(header_value(None, "x"), "")

    def test_mailto_parts(self):
        self.assertEqual(
            mailto_parts("mailto:leave%40l.example?subject=Unsub%20me&body=bye"),
            ("leave@l.example", "Unsub me", "bye"))

    def test_one_click_post_shape(self):
        seen = {}

        class Resp:
            status = 202

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(req, timeout):
            seen.update(method=req.get_method(), data=req.data,
                        ctype=req.get_header("Content-type"), url=req.full_url,
                        cookie=req.get_header("Cookie"), timeout=timeout)
            return Resp()

        status = one_click_unsubscribe("https://l.example/u?id=1", opener=opener)
        self.assertEqual(status, 202)
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["data"], b"List-Unsubscribe=One-Click")
        self.assertEqual(seen["ctype"], "application/x-www-form-urlencoded")
        self.assertIsNone(seen["cookie"])
        with self.assertRaises(ValueError):
            one_click_unsubscribe("http://l.example/u", opener=opener)


def _m(mid, conv, day, read=True):
    return {"id": mid, "conversation_id": conv, "is_read": read,
            "received": f"2026-10-{day:02d}T09:00:00Z"}


class TestGroupThreads(unittest.TestCase):
    MSGS = [_m("a3", "A", 9), _m("b1", "B", 8), _m("a2", "A", 7, read=False),
            _m("x", "", 6), _m("a1", "A", 5)]

    def test_collapsed_heads_sit_at_their_newest_message(self):
        items = group_threads(self.MSGS)
        self.assertEqual([(i["kind"], i["key"]) for i in items],
                         [("head", "thread:A"), ("single", "b1"),
                          ("single", "x")])
        head = items[0]
        self.assertEqual(head["count"], 3)
        self.assertEqual(head["mids"], ["a3", "a2", "a1"])
        self.assertTrue(head["unread"])
        self.assertEqual(head["msg"]["id"], "a3")

    def test_expanded_thread_lists_its_older_messages(self):
        items = group_threads(self.MSGS, expanded={"A"})
        self.assertEqual([i["key"] for i in items],
                         ["thread:A", "a2", "a1", "b1", "x"])
        self.assertEqual(items[1]["kind"], "child")
        self.assertTrue(items[0]["expanded"])

    def test_messages_without_conversation_never_merge(self):
        items = group_threads([_m("p", "", 2), _m("q", "", 1)])
        self.assertEqual([i["kind"] for i in items], ["single", "single"])


class TestGraphSortQuery(unittest.TestCase):
    def test_default_sort_and_filter_lead(self):
        q = graph_list_query("date", "isRead eq false")
        self.assertEqual(q["$orderby"], "receivedDateTime desc")
        self.assertTrue(q["$filter"].startswith("receivedDateTime ge "))
        self.assertTrue(q["$filter"].endswith("and isRead eq false"))

    def test_other_sorts_lead_their_filter_with_the_sort_property(self):
        for key, prop in (("from", "from/emailAddress/name"),
                          ("subject", "subject"), ("importance", "importance")):
            q = graph_list_query(key, "hasAttachments eq true")
            self.assertTrue(q["$orderby"].startswith(prop))
            self.assertIn("receivedDateTime desc", q["$orderby"])
            self.assertTrue(q["$filter"].startswith(prop))

    def test_no_filter_and_unknown_sort(self):
        self.assertEqual(graph_list_query("bogus"),
                         {"$orderby": "receivedDateTime desc"})
        self.assertEqual(graph_list_query("date_asc")["$orderby"],
                         "receivedDateTime asc")
        # Encodable by urllib (no raw spaces left after quoting).
        self.assertNotIn(" ", urllib.parse.quote(
            graph_list_query("from", "x eq 1")["$filter"]))


class TestViewPrefs(unittest.TestCase):
    def test_roundtrip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "mail-view.json")
            self.assertEqual(load_mail_view_prefs(path), {})
            store_mail_view_prefs({"threaded": True, "sort": {"a": "from"}}, path)
            self.assertEqual(load_mail_view_prefs(path),
                             {"threaded": True, "sort": {"a": "from"}})
            with open(path, "w") as fh:
                fh.write("[1, 2")
            self.assertEqual(load_mail_view_prefs(path), {})


if __name__ == "__main__":
    unittest.main()
