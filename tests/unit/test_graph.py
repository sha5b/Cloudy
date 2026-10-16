# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei

import unittest
import unittest.mock

# graph.py pulls in core.auth.msal_graph -> `import msal`, an app runtime dep
# that isn't present in a minimal RPM build chroot. Skip rather than error there
# (the helpers under test are pure; they just live behind that import).
try:
    from cloudy.modules.microsoft365.graph import GraphClient, GraphError, _split_id
    from cloudy.modules.microsoft365.graph_mail import _ical_dt
    _OK = True
except ImportError:
    _OK = False

_skip = unittest.skipUnless(_OK, "msal not installed (graph import unavailable)")


@_skip
class TestSplitId(unittest.TestCase):
    def test_splits_exact_count(self):
        self.assertEqual(_split_id("shared:a@x.com:AAA", 3),
                         ["shared", "a@x.com", "AAA"])

    def test_keeps_trailing_colons_in_last_part(self):
        # id portion may itself contain ':' — only the first count-1 are split
        self.assertEqual(_split_id("group:gid:th:read", 3),
                         ["group", "gid", "th:read"])

    def test_malformed_raises_grapherror(self):
        with self.assertRaises(GraphError):
            _split_id("justone", 3)


@_skip
class TestMessageScope(unittest.TestCase):
    def test_personal_message(self):
        base, raw, scopes = GraphClient._message_scope("AAA")
        self.assertEqual(base, "/me")
        self.assertEqual(raw, "AAA")

    def test_shared_message(self):
        base, raw, _scopes = GraphClient._message_scope("shared:a@x.com:AAA")
        self.assertEqual(base, "/users/a@x.com")
        self.assertEqual(raw, "AAA")


@_skip
class TestIcalDt(unittest.TestCase):
    """The eventMessage invite-card builder feeds _ical_dt BOTH shapes Graph
    exposes: the expanded event's dateTimeTimeZone dict and the bare
    Edm.DateTimeOffset string of startDateTime/endDateTime (a str, which used
    to raise AttributeError in the old nested dict-only helper)."""

    def test_dict_utc_gets_z(self):
        self.assertEqual(
            _ical_dt({"dateTime": "2026-06-14T09:30:00.0000000",
                      "timeZone": "UTC"}),
            "20260614T093000Z")

    def test_dict_local_zone_no_z(self):
        self.assertEqual(
            _ical_dt({"dateTime": "2026-06-14T09:30:00",
                      "timeZone": "W. Europe Standard Time"}),
            "20260614T093000")

    def test_bare_utc_string_gets_z(self):
        # eventMessage startDateTime is a plain Edm.DateTimeOffset string.
        self.assertEqual(_ical_dt("2026-06-14T09:30:00Z"), "20260614T093000Z")

    def test_bare_offset_string_keeps_wall_clock(self):
        self.assertEqual(_ical_dt("2026-06-14T11:30:00+02:00"),
                         "20260614T113000")

    def test_none_and_empty_shapes(self):
        self.assertEqual(_ical_dt(None), "")
        self.assertEqual(_ical_dt({}), "")
        self.assertEqual(_ical_dt(""), "")


@_skip
class TestMeetingInvite(unittest.TestCase):
    def _invite(self, payload):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_get", return_value=payload):
            return client._meeting_invite("MID1")

    def test_string_datetimes_do_not_crash(self):
        # The eventMessage's startDateTime/endDateTime are plain strings —
        # the old dict-only helper raised AttributeError on them.
        invite = self._invite({
            "meetingMessageType": "meetingRequest", "subject": "Sync",
            "startDateTime": "2026-06-14T09:30:00Z",
            "endDateTime": "2026-06-14T10:30:00Z",
        })
        self.assertEqual(invite["dtstart"], "20260614T093000Z")
        self.assertEqual(invite["dtend"], "20260614T103000Z")

    def test_event_dicts_preferred_over_strings(self):
        invite = self._invite({
            "meetingMessageType": "meetingRequest", "subject": "Sync",
            "startDateTime": "2026-06-14T23:30:00Z",
            "endDateTime": "2026-06-15T00:30:00Z",
            "event": {
                "subject": "Sync",
                "start": {"dateTime": "2026-06-14T09:30:00", "timeZone": "UTC"},
                "end": {"dateTime": "2026-06-14T10:30:00", "timeZone": "UTC"},
            },
        })
        self.assertEqual(invite["dtstart"], "20260614T093000Z")
        self.assertEqual(invite["dtend"], "20260614T103000Z")


@_skip
class TestSaveDraft(unittest.TestCase):
    def test_new_draft_uses_create_path(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(
                client, "_draft_with_attachments",
                return_value={"id": "D1"}) as create:
            out = client.save_draft(to=["a@b"], subject="S", body="B")
        self.assertEqual(out, {"id": "D1"})
        create.assert_called_once()
        self.assertEqual(create.call_args.args[0], "/me")  # scope base

    def test_draft_id_patches_in_place(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_patch") as patch, \
                unittest.mock.patch.object(client, "_get_all", return_value=[]), \
                unittest.mock.patch.object(client, "_post") as post:
            out = client.save_draft(to=["a@b"], subject="S", body="B",
                                    draft_id="DRAFT1")
        patch.assert_called_once()
        self.assertEqual(patch.call_args.args[0], "/me/messages/DRAFT1")
        payload = patch.call_args.args[1]
        self.assertEqual(payload["subject"], "S")
        self.assertEqual(payload["toRecipients"],
                         [{"emailAddress": {"address": "a@b"}}])
        post.assert_not_called()  # nothing new attached → no extra POSTs
        self.assertEqual(out, {"id": "DRAFT1"})

    def test_draft_id_attachments_added_to_same_draft(self):
        client = GraphClient.__new__(GraphClient)
        att = {"name": "f.txt", "content_type": "text/plain", "data": b"x"}
        with unittest.mock.patch.object(client, "_patch"), \
                unittest.mock.patch.object(client, "_get_all", return_value=[]), \
                unittest.mock.patch.object(client, "_post") as post:
            client.save_draft(to=["a@b"], subject="S", body="B",
                              attachments=[att], draft_id="DRAFT1")
        self.assertEqual(post.call_args.args[0],
                         "/me/messages/DRAFT1/attachments")
        self.assertEqual(post.call_args.args[1]["name"], "f.txt")


@_skip
class TestAuditRegressions(unittest.TestCase):
    def test_all_day_invite_is_a_date(self):
        # UTC midnight "…T000000Z" became the previous day west of UTC.
        self.assertEqual(
            _ical_dt({"dateTime": "2026-06-14T00:00:00.0000000",
                      "timeZone": "UTC"}, True), "20260614")

    def test_null_subject_and_preview_do_not_crash(self):
        row = GraphClient._message_row({"id": "A", "subject": None,
                                        "bodyPreview": None})
        self.assertEqual(row["subject"], "(no subject)")
        self.assertEqual(row["preview"], "")

    def test_null_event_fields(self):
        ev = GraphClient._events_from_json({"value": [{
            "id": "e", "subject": None, "start": None, "end": None,
            "location": {"displayName": None}}]})[0]
        self.assertEqual(ev["subject"], "(no title)")
        self.assertEqual((ev["start"], ev["location"]), ("", ""))

    def test_shared_draft_id_is_unprefixed(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_patch") as patch, \
                unittest.mock.patch.object(client, "_get_all", return_value=[]), \
                unittest.mock.patch.object(client, "_post"):
            client.save_draft(to=["a@b"], subject="S", body="B",
                              source="shared", address="ops@x.com",
                              draft_id="shared:ops@x.com:RAW1")
        self.assertEqual(patch.call_args.args[0],
                         "/users/ops@x.com/messages/RAW1")

    def test_search_escapes_embedded_quote(self):
        import urllib.parse
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_get",
                                        return_value={"value": []}) as get:
            client.list_messages_page("inbox", query='say "hi"')
        url = urllib.parse.unquote(get.call_args.args[0])
        self.assertIn('$search="say \\"hi\\""', url)


@_skip
class TestCreateUpdateEvent(unittest.TestCase):
    def test_create_event_uses_local_wall_clock_and_timezone(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_post") as post:
            # 12:00 UTC -> should be rendered as local wall-clock if test tz differs
            client.create_event(
                subject="S",
                start_iso="2026-06-16T12:00:00Z",
                end_iso="2026-06-16T13:00:00Z",
            )
            payload = post.call_args.args[1]
            self.assertEqual(payload["start"]["timeZone"], payload["end"]["timeZone"])
            self.assertIn(payload["start"]["dateTime"], ("2026-06-16T12:00:00", "2026-06-16T14:00:00"))
            self.assertIn(payload["end"]["dateTime"], ("2026-06-16T13:00:00", "2026-06-16T15:00:00"))
            self.assertFalse(payload["isAllDay"])

    def test_create_all_day_event_marks_midnight(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_post") as post:
            client.create_event(
                subject="S",
                start_iso="2026-06-16T12:00:00Z",
                end_iso="2026-06-17T12:00:00Z",
                all_day=True,
            )
            payload = post.call_args.args[1]
            self.assertTrue(payload["isAllDay"])
            self.assertIn("T00:00:00", payload["start"]["dateTime"])
            self.assertIn("T00:00:00", payload["end"]["dateTime"])

    def test_update_event_rejects_group(self):
        client = GraphClient.__new__(GraphClient)
        with self.assertRaises(GraphError):
            client.update_event("group:g:e", subject="S", start_iso="2026-06-16T12:00:00Z", end_iso="2026-06-16T13:00:00Z")


@_skip
class TestListEvents(unittest.TestCase):
    def test_list_events_requests_local_timezone_header(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_get_all", return_value=[]) as get_all:
            list(client.list_events("2026-06-16T00:00:00Z", "2026-06-17T00:00:00Z"))
            # The "Me" source now aggregates: first call is the default
            # calendarView (with the timezone header), later calls enumerate
            # the other calendars.
            args = get_all.call_args_list[0].args
            self.assertEqual(len(args), 3)
            self.assertIn("/me/calendarView", args[0])
            headers = args[2]
            self.assertIn("Prefer", headers)
            self.assertIn('outlook.timezone="', headers["Prefer"])

    def test_list_events_routes_specific_calendar(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_get_all", return_value=[]) as get_all:
            list(client.list_events("2026-06-16T00:00:00Z", "2026-06-17T00:00:00Z",
                                    calendar_id="me:CAL1"))
            path = get_all.call_args.args[0]
            self.assertIn("/me/calendars/CAL1/calendarView", path)

    def test_list_events_routes_shared_calendar(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_get_all", return_value=[]) as get_all:
            list(client.list_events("2026-06-16T00:00:00Z", "2026-06-17T00:00:00Z",
                                    calendar_id="shared:a@x.com:CAL2"))
            path, scope = get_all.call_args.args[0], get_all.call_args.args[1]
            self.assertIn("/users/a@x.com/calendars/CAL2/calendarView", path)
            self.assertIn("Calendars.ReadWrite.Shared", scope)

    def test_list_events_routes_group_calendar(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_get_all", return_value=[{"id": "E1"}]) as get_all:
            events = list(client.list_events("2026-06-16T00:00:00Z", "2026-06-17T00:00:00Z",
                                             calendar_id="group:G1"))
            path = get_all.call_args.args[0]
            self.assertIn("/groups/G1/calendarView", path)
            self.assertEqual(events[0]["id"], "group:G1:E1")


@_skip
class TestEventsFromJson(unittest.TestCase):
    def test_normalizes_fields(self):
        data = {"value": [{
            "id": "e1", "subject": "Sync",
            "start": {"dateTime": "2026-06-16T09:00:00"},
            "end": {"dateTime": "2026-06-16T10:00:00"},
            "location": {"displayName": "Room 1"}, "isAllDay": False,
        }]}
        out = GraphClient._events_from_json(data)
        self.assertEqual(len(out), 1)
        ev = out[0]
        self.assertEqual(ev["subject"], "Sync")
        self.assertEqual(ev["location"], "Room 1")
        self.assertFalse(ev["all_day"])

    def test_missing_location_defaults_blank(self):
        data = {"value": [{"id": "e", "start": {}, "end": {}}]}
        ev = GraphClient._events_from_json(data)[0]
        self.assertEqual(ev["location"], "")
        self.assertEqual(ev["subject"], "(no title)")

    def test_empty(self):
        self.assertEqual(GraphClient._events_from_json({}), [])


@_skip
class TestMessageRowMeetingFlag(unittest.TestCase):
    def test_event_message_is_flagged(self):
        m = {"id": "A", "subject": "S",
             "@odata.type": "#microsoft.graph.eventMessageRequest"}
        self.assertTrue(GraphClient._message_row(m)["meeting"])

    def test_plain_message_is_not(self):
        self.assertFalse(GraphClient._message_row({"id": "A"})["meeting"])


@_skip
class TestSplitAttachments(unittest.TestCase):
    def test_small_stay_inline(self):
        atts = [{"name": "a", "data": b"x" * 1000}]
        small, big = GraphClient._split_attachments(atts)
        self.assertEqual(len(small), 1)
        self.assertEqual(big, [])

    def test_large_goes_to_upload_session(self):
        atts = [{"name": "big", "data": b"x" * 3_000_000}]
        small, big = GraphClient._split_attachments(atts)
        self.assertEqual(small, [])
        self.assertEqual(len(big), 1)

    def test_budget_is_cumulative(self):
        # Two 1.5 MB files fit the ~4 MB request cap individually but not
        # together — the second must spill to an upload session.
        atts = [{"name": "a", "data": b"x" * 1_500_000},
                {"name": "b", "data": b"y" * 1_500_000}]
        small, big = GraphClient._split_attachments(atts)
        self.assertEqual([a["name"] for a in small], ["a"])
        self.assertEqual([a["name"] for a in big], ["b"])

    def test_none_is_empty(self):
        self.assertEqual(GraphClient._split_attachments(None), ([], []))


@_skip
class TestChatSystemEvents(unittest.TestCase):
    @staticmethod
    def _event(dtype, detail=None, **msg):
        d = {"@odata.type": f"#microsoft.graph.{dtype}"}
        d.update(detail or {})
        return {"id": "m1", "createdDateTime": "2026-07-14T08:00:00Z",
                "eventDetail": d, **msg}

    def test_members_added(self):
        row = GraphClient._system_event_row(self._event(
            "membersAddedEventMessageDetail",
            {"initiator": {"user": {"id": "u1", "displayName": "Philip"}},
             "members": [{"id": "u2", "displayName": "Jacob"}],
             "visibleHistoryStartDateTime": "2026-07-04T08:00:00Z"}))
        self.assertTrue(row["system"])
        self.assertEqual(
            row["text"],
            "Philip added Jacob and shared chat history from the past 10 days")

    def test_member_left_when_initiator_removed_self(self):
        row = GraphClient._system_event_row(self._event(
            "membersDeletedEventMessageDetail",
            {"initiator": {"user": {"id": "u2", "displayName": "Jacob"}},
             "members": [{"id": "u2", "displayName": "Jacob"}]}))
        self.assertEqual(row["text"], "Jacob left the chat")

    def test_member_removed_by_other(self):
        row = GraphClient._system_event_row(self._event(
            "membersDeletedEventMessageDetail",
            {"initiator": {"user": {"id": "u1", "displayName": "Philip"}},
             "members": [{"id": "u2", "displayName": "Jacob"}]}))
        self.assertEqual(row["text"], "Philip removed Jacob")

    def test_missing_names_fall_back(self):
        row = GraphClient._system_event_row(self._event(
            "membersAddedEventMessageDetail",
            {"members": [{"id": "u2"}]}))
        self.assertEqual(row["text"], "Someone added Someone")

    def test_rename_and_calls(self):
        row = GraphClient._system_event_row(self._event(
            "chatRenamedEventMessageDetail",
            {"initiator": {"user": {"id": "u1", "displayName": "P"}},
             "chatDisplayName": "New name"}))
        self.assertEqual(row["text"], "P renamed the chat to “New name”")
        self.assertEqual(GraphClient._system_event_row(self._event(
            "callEndedEventMessageDetail"))["text"], "Call ended")

    def test_unknown_event_hidden(self):
        self.assertIsNone(GraphClient._system_event_row(self._event(
            "teamsAppInstalledEventMessageDetail")))

    def test_all_history_suffix(self):
        row = GraphClient._system_event_row(self._event(
            "membersAddedEventMessageDetail",
            {"members": [{"id": "u2", "displayName": "J"}],
             "visibleHistoryStartDateTime": "0001-01-01T00:00:00Z"}))
        self.assertIn("shared all chat history", row["text"])


@_skip
class TestUserBind(unittest.TestCase):
    def test_plain_upn(self):
        from cloudy.modules.microsoft365.graph_chat import _user_bind
        self.assertTrue(_user_bind("a@x.com").endswith("/users('a@x.com')"))

    def test_apostrophe_doubled(self):
        # OData quoting: an embedded ' in a UPN (o'brien@…) must be doubled
        # or the user@odata.bind URL breaks the whole request.
        from cloudy.modules.microsoft365.graph_chat import _user_bind
        self.assertTrue(_user_bind("o'brien@x.com")
                        .endswith("/users('o''brien@x.com')"))


@_skip
class TestCollectionPagination(unittest.TestCase):
    """The full-enumeration listings (folders/groups/contacts/drives) must
    follow ``@odata.nextLink`` — Graph silently truncates at ``$top``/its
    default page otherwise (the audit backlog item). A FIFO fake ``_get``
    scripts the two-page responses; an empty queue afterwards proves every
    page was consumed."""

    @staticmethod
    def _client(responses):
        client = GraphClient.__new__(GraphClient)
        queue = list(responses)
        client._get = lambda path, scopes, headers=None: queue.pop(0)
        return client, queue

    def test_folders_follow_nextlink(self):
        def f(fid, name, unread=0):
            return {"id": fid, "displayName": name,
                    "unreadItemCount": unread, "childFolderCount": 0}

        client, queue = self._client([
            {"value": [f("F1", "Inbox", 2)],
             "@odata.nextLink":
                 "https://graph.microsoft.com/v1.0/me/mailFolders?$skiptoken=2"},
            {"value": [f("F2", "Archive")]},
        ])
        pages = client._get
        # The well-known alias probes run in parallel, so they're answered
        # by path (not from the FIFO): inbox → F1, archive → F2, others 404.
        aliases = {"inbox": "F1", "archive": "F2"}

        def get(path, scopes, headers=None):
            if path.endswith("?$select=id"):
                alias = path.rsplit("/", 1)[1].split("?")[0]
                if alias in aliases:
                    return {"id": aliases[alias]}
                raise GraphError("Graph 404: no such folder")
            return pages(path, scopes, headers)

        client._get = get
        folders = client.list_folders()
        # Both pages' folders present; priority sort puts Inbox before Archive.
        self.assertEqual([x["id"] for x in folders], ["F1", "F2"])
        self.assertEqual(folders[0]["unread"], 2)
        self.assertEqual(folders[0]["well_known"], "inbox")
        self.assertEqual(folders[1]["well_known"], "archive")
        self.assertEqual(queue, [])

    def test_groups_follow_nextlink(self):
        def g(gid, name):
            return {"id": gid, "displayName": name, "groupTypes": ["Unified"],
                    "@odata.type": "#microsoft.graph.group"}

        client, queue = self._client([
            {"value": [g("G1", "Zebra"),
                       {"@odata.type": "#microsoft.graph.user"}],  # non-group
             "@odata.nextLink":
                 "https://graph.microsoft.com/v1.0/me/memberOf?$skiptoken=2"},
            {"value": [g("G2", "alpha")]},
        ])
        groups = client.list_groups()
        self.assertEqual([x["id"] for x in groups], ["G2", "G1"])  # name sort
        self.assertEqual(queue, [])

    def test_contacts_follow_nextlink(self):
        def p(pid, addr):
            return {"displayName": pid,
                    "scoredEmailAddresses": [{"address": addr}]}

        client, queue = self._client([
            {"value": [p("A", "a@x.com")],
             "@odata.nextLink":
                 "https://graph.microsoft.com/v1.0/me/people?$skiptoken=2"},
            {"value": [p("B", "b@x.com"), p("A2", "a@x.com")]},  # dupe addr
            {"value": []},  # contact folders (none)
            {"value": [{"displayName": "C",
                        "emailAddresses": [{"address": "c@x.com"}]}],
             "@odata.nextLink":
                 "https://graph.microsoft.com/v1.0/me/contacts?$skiptoken=2"},
            {"value": [{"displayName": "D",
                        "emailAddresses": [{"address": "d@x.com"}]}]},
        ])
        contacts = client.list_contacts()
        self.assertEqual([c["email"] for c in contacts],
                         ["a@x.com", "b@x.com", "c@x.com", "d@x.com"])
        self.assertEqual(queue, [])

    def test_drives_follow_nextlink(self):
        client, queue = self._client([
            {"value": [{"id": "D1", "name": "OneDrive", "driveType": "personal",
                        "webUrl": "https://d1"}],
             "@odata.nextLink":
                 "https://graph.microsoft.com/v1.0/me/drives?$skiptoken=2"},
            {"value": [{"id": "D2", "name": "Docs", "driveType": "business",
                        "webUrl": "https://d2"}]},
        ])
        drives = client.list_drives()
        self.assertEqual([d.id for d in drives], ["D1", "D2"])
        self.assertEqual(drives[1].name, "Docs")
        self.assertEqual(queue, [])

    def test_get_all_caps_runaway_cursor(self):
        # A server that always answers with another nextLink must stop at
        # max_pages, not loop forever.
        client = GraphClient.__new__(GraphClient)
        client._get = lambda *_a: {"value": [1], "@odata.nextLink": "more"}
        self.assertEqual(client._get_all("/x", [], max_pages=5), [1] * 5)


@_skip
class TestChatMessageRow(unittest.TestCase):
    @staticmethod
    def _row(**extra):
        m = {"id": "m1", "from": {"user": {"id": "u1", "displayName": "Ann"}},
             "body": {"contentType": "text", "content": "hi"},
             "createdDateTime": "2026-08-20T10:00:00Z"}
        m.update(extra)
        return GraphClient._chat_message_row(m, "me-id", "c1")

    def test_edited_flag_from_last_edited(self):
        row = self._row(lastEditedDateTime="2026-08-20T11:00:00Z")
        self.assertTrue(row["edited"])

    def test_unedited_when_never_touched(self):
        self.assertFalse(self._row()["edited"])


@_skip
class TestReactions(unittest.TestCase):
    def test_unset_reaction_posts_unsetreaction(self):
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_post") as post:
            client.unset_reaction("c1", "m1", "👍")
        path, body = post.call_args.args[0], post.call_args.args[1]
        self.assertEqual(path, "/chats/c1/messages/m1/unsetReaction")
        self.assertEqual(body, {"reactionType": "👍"})


if __name__ == "__main__":
    unittest.main()


class _RecGraph:
    """A GraphClient whose HTTP verbs are recorded (and scripted)."""

    @staticmethod
    def make(responses=None):
        client = GraphClient.__new__(GraphClient)
        client.calls = []
        responses = dict(responses or {})

        def rec(method):
            def call(path, body=None, scopes=None, *a, **k):
                client.calls.append((method, path, body))
                for key, value in responses.items():
                    if key in path and method in ("POST", "GET"):
                        return value
                return {}
            return call

        client._post = rec("POST")
        client._patch = rec("PATCH")
        client._delete = lambda path, scopes: client.calls.append(
            ("DELETE", path, None))
        client._get = rec("GET")
        client._get_all = lambda path, scopes, *a, **k: client.calls.append(
            ("GETALL", path, None)) or responses.get("GETALL", [])
        client._put_chunk = lambda url, part, start, total: client.calls.append(
            ("CHUNK", url, (start, len(part), total)))
        return client


@_skip
class TestReplyKeepsEdits(unittest.TestCase):
    """Reply / Reply-all used to drop the composer's To/Cc/Bcc/Subject: the
    plain reply action only knows the original recipients. Edited replies go
    createReply[All] → PATCH → send."""

    def test_edited_reply_all_goes_through_a_draft(self):
        client = _RecGraph.make({"/createReplyAll": {"id": "D1"}})
        client.reply_mail("M1", "<p>hi</p>", reply_all=True, html=True,
                          to=["a@x.com"], cc=[], bcc=["b@x.com"],
                          subject="Re: changed", importance="high",
                          read_receipt=True)
        methods = [(m, p) for m, p, _b in client.calls]
        self.assertEqual(methods[0], ("POST", "/me/messages/M1/createReplyAll"))
        # The new text rides as the action's comment (Exchange quotes the
        # original underneath), not as a body that would replace the quote.
        self.assertEqual(client.calls[0][2], {"comment": "<p>hi</p>"})
        self.assertEqual(methods[1], ("PATCH", "/me/messages/D1"))
        patch = client.calls[1][2]
        self.assertEqual(patch["toRecipients"],
                         [{"emailAddress": {"address": "a@x.com"}}])
        self.assertEqual(patch["ccRecipients"], [])  # cleared Cc really clears
        self.assertEqual(patch["bccRecipients"],
                         [{"emailAddress": {"address": "b@x.com"}}])
        self.assertEqual(patch["subject"], "Re: changed")
        self.assertEqual(patch["importance"], "high")
        self.assertTrue(patch["isReadReceiptRequested"])
        self.assertEqual(methods[-1], ("POST", "/me/messages/D1/send"))

    def test_unedited_legacy_reply_uses_the_action(self):
        client = _RecGraph.make()
        client.reply_mail("M1", "hi", reply_all=False)
        self.assertEqual(client.calls[0][1], "/me/messages/M1/reply")
        self.assertEqual(client.calls[0][2]["comment"], "hi")

    def test_shared_reply_routes_to_the_mailbox(self):
        client = _RecGraph.make({"/createReply": {"id": "D2"}})
        client.reply_mail("shared:ops@x.com:RAW", "hi", to=["a@x.com"],
                          subject="Re: s")
        self.assertEqual(client.calls[0][1],
                         "/users/ops@x.com/messages/RAW/createReply")
        self.assertEqual(client.calls[-1][1], "/users/ops@x.com/messages/D2/send")

    def test_failed_send_deletes_the_orphan_draft(self):
        client = _RecGraph.make({"/createReply": {"id": "D3"}})

        def boom(path, body=None, scopes=None):
            client.calls.append(("POST", path, body))
            if path.endswith("/send"):
                raise GraphError("Graph 500: nope")
            return {"id": "D3"}

        client._post = boom
        with self.assertRaises(GraphError):
            client.reply_mail("M1", "hi", to=["a@x.com"], subject="Re: x")
        self.assertIn(("DELETE", "/me/messages/D3", None), client.calls)

    def test_scheduled_reply_sets_deferred_send(self):
        client = _RecGraph.make({"/createReply": {"id": "D4"}})
        client.reply_mail("M1", "hi", to=["a@x.com"], subject="Re: x",
                          send_at="2026-10-17T06:00:00Z")
        patch = client.calls[1][2]
        self.assertEqual(patch["singleValueExtendedProperties"],
                         [{"id": "SystemTime 0x3FEF",
                           "value": "2026-10-17T06:00:00Z"}])


@_skip
class TestForwardKeepsEdits(unittest.TestCase):
    def test_edited_subject_and_bcc_use_create_forward(self):
        client = _RecGraph.make({"/createForward": {"id": "F1"}})
        client.forward_mail("M1", ["a@x.com"], "fyi", html=True, cc=["c@x.com"],
                            bcc=["b@x.com"], subject="Fwd: new")
        self.assertEqual(client.calls[0][1], "/me/messages/M1/createForward")
        self.assertEqual(client.calls[0][2]["toRecipients"],
                         [{"emailAddress": {"address": "a@x.com"}}])
        patch = client.calls[1][2]
        self.assertEqual(patch["subject"], "Fwd: new")
        self.assertIn("bccRecipients", patch)
        self.assertEqual(client.calls[-1][1], "/me/messages/F1/send")

    def test_plain_forward_uses_native_action(self):
        client = _RecGraph.make()
        client.forward_mail("M1", ["a@x.com"], "fyi")
        self.assertEqual(client.calls[0][1], "/me/messages/M1/forward")


@_skip
class TestMailActions(unittest.TestCase):
    def test_archive_junk_restore_move_to_well_known_and_return_new_id(self):
        client = _RecGraph.make({"/move": {"id": "NEW"}})
        self.assertEqual(client.archive_message("M1"), "NEW")
        self.assertEqual(client.calls[-1][2], {"destinationId": "archive"})
        client.set_junk("M1", True)
        self.assertEqual(client.calls[-1][2], {"destinationId": "junkemail"})
        client.set_junk("M1", False)
        self.assertEqual(client.calls[-1][2], {"destinationId": "inbox"})
        # Shared ids keep their routing prefix on the re-keyed id.
        self.assertEqual(client.move_message("shared:o@x.com:R", "shared:o@x.com:F"),
                         "shared:o@x.com:NEW")
        self.assertEqual(client.calls[-1][1], "/users/o@x.com/messages/R/move")

    def test_delete_moves_to_deleted_items_permanent_deletes(self):
        client = _RecGraph.make({"/move": {"id": "NEW"}})
        self.assertEqual(client.delete_message("M1"), "NEW")
        self.assertEqual(client.calls[-1][2], {"destinationId": "deleteditems"})
        client.delete_message("M1", permanent=True)
        self.assertEqual(client.calls[-1][:2], ("DELETE", "/me/messages/M1"))

    def test_categories_patch(self):
        client = _RecGraph.make()
        client.set_categories("M1", ["Red", "", "Blue"])
        self.assertEqual(client.calls[-1][2], {"categories": ["Red", "Blue"]})

    def test_folder_crud(self):
        client = _RecGraph.make({"/mailFolders": {"id": "N", "displayName": "X"}})
        self.assertEqual(client.create_folder("X"), {"id": "N", "name": "X"})
        self.assertEqual(client.calls[-1][1], "/me/mailFolders")
        client.create_folder("Y", "P1")
        self.assertEqual(client.calls[-1][1], "/me/mailFolders/P1/childFolders")
        client.rename_folder("P1", "Z")
        self.assertEqual(client.calls[-1], ("PATCH", "/me/mailFolders/P1",
                                            {"displayName": "Z"}))
        client.delete_folder("shared:o@x.com:F")
        self.assertEqual(client.calls[-1][:2],
                         ("DELETE", "/users/o@x.com/mailFolders/F"))


@_skip
class TestListFilters(unittest.TestCase):
    def _url(self, **kw):
        import urllib.parse
        client = GraphClient.__new__(GraphClient)
        with unittest.mock.patch.object(client, "_get",
                                        return_value={"value": []}) as get:
            client.list_messages_page("inbox", **kw)
        return urllib.parse.unquote(get.call_args.args[0])

    def test_unread_filter_leads_with_orderby_property(self):
        url = self._url(filter_kind="unread")
        self.assertIn("$filter=receivedDateTime ge 1900-01-01T00:00:00Z and "
                      "isRead eq false", url)
        self.assertIn("$orderby=receivedDateTime desc", url)

    def test_flagged_and_attachments(self):
        self.assertIn("flag/flagStatus eq 'flagged'", self._url(filter_kind="flagged"))
        self.assertIn("hasAttachments eq true", self._url(filter_kind="attachments"))

    def test_search_with_attachment_filter_uses_kql(self):
        url = self._url(query="report", filter_kind="attachments")
        self.assertIn('$search="report hasattachments:true"', url)
        self.assertNotIn("$filter", url)

    def test_search_with_unread_filters_locally(self):
        client = GraphClient.__new__(GraphClient)
        page = {"value": [{"id": "a", "isRead": True}, {"id": "b", "isRead": False}]}
        with unittest.mock.patch.object(client, "_get", return_value=page):
            rows, _tok = client.list_messages_page("inbox", query="x",
                                                   filter_kind="unread")
        self.assertEqual([r["id"] for r in rows], ["b"])

    def test_row_carries_attachments_categories_conversation(self):
        row = GraphClient._message_row({"id": "a", "hasAttachments": True,
                                        "categories": ["Red"],
                                        "conversationId": "C"})
        self.assertTrue(row["has_attachments"])
        self.assertEqual(row["categories"], ["Red"])
        self.assertEqual(row["conversation_id"], "C")


@_skip
class TestDraftAttachmentSync(unittest.TestCase):
    def test_resave_adds_missing_and_drops_removed(self):
        client = _RecGraph.make({"GETALL": [
            {"id": "A1", "name": "keep.txt", "isInline": False},
            {"id": "A2", "name": "gone.txt", "isInline": False},
            {"id": "A3", "name": "img0-abc.png", "isInline": True},
        ]})
        client.save_draft(to=["a@b"], subject="S", body="B", draft_id="D1",
                          attachments=[
                              {"name": "keep.txt", "data": b"k"},
                              {"name": "new.txt", "data": b"n"},
                              {"name": "img0-abc.png", "data": b"i",
                               "inline": True, "content_id": "img0-abc@cloudy"},
                          ])
        posted = [b["name"] for m, p, b in client.calls
                  if m == "POST" and p.endswith("/attachments")]
        self.assertEqual(posted, ["new.txt"])  # nothing re-attached twice
        self.assertIn(("DELETE", "/me/messages/D1/attachments/A2", None),
                      client.calls)

    def test_send_and_delete_draft_route_shared_ids(self):
        client = _RecGraph.make()
        client.send_draft("shared:o@x.com:D")
        self.assertEqual(client.calls[-1][1], "/users/o@x.com/messages/D/send")
        client.delete_draft("D9")
        self.assertEqual(client.calls[-1][:2], ("DELETE", "/me/messages/D9"))

    def test_new_shared_draft_returns_prefixed_id(self):
        client = _RecGraph.make({"/messages": {"id": "RAW"}})
        out = client.save_draft(to=["a@b"], subject="S", body="B",
                                source="shared", address="o@x.com")
        self.assertEqual(out["id"], "shared:o@x.com:RAW")


@_skip
class TestItemAttachments(unittest.TestCase):
    def test_item_attachment_is_an_eml_and_reference_skipped(self):
        client = _RecGraph.make({"/attachments": {"value": [
            {"id": "I", "name": "Fwd: plan", "@odata.type":
             "#microsoft.graph.itemAttachment", "size": 10},
            {"id": "R", "name": "link", "@odata.type":
             "#microsoft.graph.referenceAttachment"},
            {"id": "F", "name": "a.pdf", "contentType": "application/pdf",
             "@odata.type": "#microsoft.graph.fileAttachment"},
        ]}})
        atts = client._file_attachments("/me", "M", True, None)
        self.assertEqual([(a["id"], a["name"], a["content_type"]) for a in atts],
                         [("I", "Fwd: plan.eml", "message/rfc822"),
                          ("F", "a.pdf", "application/pdf")])
