# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Calendar request shapes of both REST clients (no network): recurrence,
reminders, show-as, sensitivity, time zones, target calendar, RSVP comment /
proposed time, cancel / forward, attachments, free/busy, search, and the
normalized list/detail fields the views rely on."""

import unittest
import unittest.mock
from zoneinfo import ZoneInfo

from cloudy.modules.gmail import google_client
from cloudy.modules.gmail.google_client import GoogleClient, GoogleError
from cloudy.widgets import event_time

try:
    from cloudy.modules.microsoft365.graph import GraphClient, GraphError
    _GRAPH = True
except ImportError:  # msal missing in a minimal build chroot
    _GRAPH = False

_skip_graph = unittest.skipUnless(_GRAPH, "msal not installed (graph import unavailable)")

_REC = {"freq": "weekly", "interval": 1, "days": ["wednesday"], "end": "never",
        "until": "", "count": 0}


class _VienneseClock(unittest.TestCase):
    def setUp(self):
        self._tz = event_time.local_tz_key
        event_time.local_tz_key = lambda: "Europe/Vienna"
        self._gz = google_client._local_zone
        google_client._local_zone = lambda: ZoneInfo("Europe/Vienna")
        if _GRAPH:
            self._graph_tz = GraphClient._local_tz
            GraphClient._local_tz = staticmethod(lambda: "Europe/Vienna")

    def tearDown(self):
        event_time.local_tz_key = self._tz
        google_client._local_zone = self._gz
        if _GRAPH:
            GraphClient._local_tz = self._graph_tz


@_skip_graph
class TestGraphCalendar(_VienneseClock):
    def _client(self):
        return GraphClient.__new__(GraphClient)

    def test_create_with_options_and_calendar(self):
        c = self._client()
        with unittest.mock.patch.object(c, "_post", return_value={"id": "N"}) as post:
            c.create_event(subject="S", start_iso="2026-07-01T07:00:00Z",
                           end_iso="2026-07-01T08:00:00Z", recurrence=_REC,
                           reminder=30, show_as="oof", private=True,
                           categories=["Red"], time_zone="America/New_York",
                           calendar_id="CAL2")
        path, body = post.call_args.args[0], post.call_args.args[1]
        self.assertEqual(path, "/me/calendars/CAL2/events")
        self.assertEqual(body["start"], {"dateTime": "2026-07-01T03:00:00",
                                         "timeZone": "America/New_York"})
        self.assertEqual(body["recurrence"]["pattern"]["daysOfWeek"], ["wednesday"])
        self.assertEqual(body["recurrence"]["range"]["startDate"], "2026-07-01")
        self.assertEqual((body["isReminderOn"], body["reminderMinutesBeforeStart"]),
                         (True, 30))
        self.assertEqual(body["showAs"], "oof")
        self.assertEqual(body["sensitivity"], "private")
        self.assertEqual(body["categories"], ["Red"])

    def test_reminder_off_and_attachments_uploaded(self):
        c = self._client()
        calls = []

        def post(path, body, scopes):
            calls.append((path, body))
            return {"id": "N"} if path.endswith("/events") else {}

        with unittest.mock.patch.object(c, "_post", side_effect=post):
            c.create_event(subject="S", start_iso="2026-07-01T07:00:00Z",
                           end_iso="2026-07-01T08:00:00Z", reminder=-1,
                           attachments=[{"name": "a.txt", "data": b"hi",
                                         "content_type": "text/plain"}])
        self.assertFalse(calls[0][1]["isReminderOn"])
        self.assertNotIn("reminderMinutesBeforeStart", calls[0][1])
        self.assertEqual(calls[1][0], "/me/events/N/attachments")
        self.assertEqual(calls[1][1]["contentBytes"], "aGk=")

    def test_large_attachment_uses_upload_session(self):
        c = self._client()
        big = b"x" * 5_000_000  # > the 3 MB inline cap and > one chunk
        with unittest.mock.patch.object(c, "_post", return_value={"uploadUrl": "U"}) \
                as post, unittest.mock.patch.object(c, "_put_chunk") as put:
            c.add_event_attachments("E", [{"name": "big.bin", "data": big}])
        self.assertTrue(post.call_args.args[0].endswith(
            "/me/events/E/attachments/createUploadSession"))
        self.assertGreater(put.call_count, 1)

    def test_update_untouched_options_omitted(self):
        c = self._client()
        with unittest.mock.patch.object(c, "_patch", return_value={}) as patch:
            c.update_event("shared:a@x.com:E", subject="S",
                           start_iso="2026-07-01T07:00:00Z",
                           end_iso="2026-07-01T08:00:00Z", online=True)
        path, body = patch.call_args.args[0], patch.call_args.args[1]
        self.assertEqual(path, "/users/a@x.com/events/E")
        for key in ("recurrence", "isReminderOn", "showAs", "sensitivity",
                    "categories", "attendees", "body", "location"):
            self.assertNotIn(key, body)
        self.assertTrue(body["isOnlineMeeting"])

    def test_respond_with_proposed_time(self):
        c = self._client()
        with unittest.mock.patch.object(c, "_post") as post:
            c.respond_event("E", "decline", "clash", False,
                            proposed_start_iso="2026-07-01T09:00:00Z",
                            proposed_end_iso="2026-07-01T10:00:00Z")
        body = post.call_args.args[1]
        self.assertTrue(body["sendResponse"])  # a proposal must be sent
        self.assertEqual(body["proposedNewTime"]["start"]["dateTime"],
                         "2026-07-01T11:00:00")
        with self.assertRaises(GraphError):
            c.respond_event("E", "accept", proposed_start_iso="x", proposed_end_iso="y")

    def test_cancel_forward_attachment_paths(self):
        c = self._client()
        with unittest.mock.patch.object(c, "_post") as post:
            c.cancel_event("shared:a@x.com:E", "sorry")
            self.assertEqual(post.call_args.args[0], "/users/a@x.com/events/E/cancel")
            self.assertEqual(post.call_args.args[1], {"comment": "sorry"})
            c.forward_event("E", ["b@x.com"], "fyi")
            self.assertEqual(post.call_args.args[0], "/me/events/E/forward")
            self.assertEqual(post.call_args.args[1]["toRecipients"],
                             [{"emailAddress": {"address": "b@x.com"}}])
        with self.assertRaises(GraphError):
            c.cancel_event("group:g:E")
        with unittest.mock.patch.object(c, "_get_raw", return_value=b"x") as raw:
            c.fetch_event_attachment("E", "A")
        self.assertEqual(raw.call_args.args[0], "/me/events/E/attachments/A/$value")

    def test_get_schedule(self):
        c = self._client()
        with unittest.mock.patch.object(c, "_post", return_value={"value": [
                {"scheduleId": "Ann@x.com", "availabilityView": "0120"},
                {"scheduleId": "bob@x.com", "error": {"message": "no access"}}]}) as post:
            out = c.get_schedule(["Ann@x.com", "bob@x.com"],
                                 "2026-07-01T06:00:00", "2026-07-01T22:00:00", 30)
        body = post.call_args.args[1]
        self.assertEqual(body["startTime"]["timeZone"], "Europe/Vienna")
        self.assertEqual(body["availabilityViewInterval"], 30)
        self.assertEqual(out["ann@x.com"]["view"], "0120")
        self.assertEqual(out["bob@x.com"]["error"], "no access")

    def test_search_hits_and_fallback(self):
        c = self._client()
        hit = {"value": [{"hitsContainers": [{"hits": [{
            "hitId": "E1", "resource": {
                "subject": "Budget", "start": {"dateTime": "2026-07-01T07:00:00Z"},
                "end": {"dateTime": "2026-07-01T08:00:00Z"}}}]}]}]}
        with unittest.mock.patch.object(c, "_post", return_value=hit):
            out = c.search_events("budget")
        self.assertEqual(out[0]["id"], "E1")
        self.assertEqual(out[0]["start"], "2026-07-01T09:00:00")  # UTC → Vienna
        with unittest.mock.patch.object(c, "_post", side_effect=GraphError("400")), \
                unittest.mock.patch.object(c, "_get", return_value={"value": [
                    {"id": "E2", "subject": "Budget"}]}) as get:
            out = c.search_events("o'neil")
        self.assertIn("contains%28subject%2C%27o%27%27neil%27%29", get.call_args.args[0])
        self.assertEqual(out[0]["id"], "E2")

    def test_list_fields_and_prefixed_series(self):
        items = [{"id": "E1", "subject": "S", "type": "occurrence",
                  "seriesMasterId": "M1", "showAs": "tentative",
                  "sensitivity": "private", "categories": ["Red"],
                  "isOrganizer": True, "isCancelled": True}]
        c = self._client()
        with unittest.mock.patch.object(c, "_get_all", return_value=items):
            ev = c.list_events("a", "b", calendar_id="shared:a@x.com:CAL")[0]
        self.assertEqual(ev["id"], "shared:a@x.com:E1")
        self.assertEqual(ev["series_id"], "shared:a@x.com:M1")
        self.assertTrue(ev["recurring"])
        self.assertTrue(ev["private"])
        self.assertTrue(ev["cancelled"])
        self.assertEqual(ev["show_as"], "tentative")
        self.assertTrue(ev["is_organizer"])

    def test_me_source_tags_calendar_colour_and_readonly(self):
        c = self._client()

        def get_all(path, scopes, headers=None, **_kw):
            if path.startswith("/me/calendars?"):
                return [{"id": "D", "name": "Calendar", "isDefaultCalendar": True,
                         "hexColor": "#123456", "canEdit": True},
                        {"id": "X", "name": "Boss", "hexColor": "#abcdef",
                         "canEdit": False}]
            if path.startswith("/me/calendars/X/"):
                return [{"id": "B1", "subject": "Boss mtg", "isOrganizer": True}]
            return [{"id": "M1", "subject": "Mine", "isOrganizer": True}]

        with unittest.mock.patch.object(c, "_get_all", side_effect=get_all):
            evs = {e["id"]: e for e in c.list_events("a", "b")}
        self.assertEqual(evs["M1"]["calendar_id"], "D")
        self.assertEqual(evs["M1"]["color"], "#123456")
        self.assertTrue(evs["M1"]["is_organizer"])
        self.assertEqual(evs["B1"]["calendar"], "Boss")
        self.assertFalse(evs["B1"]["is_organizer"])  # read-only shared-in calendar

    def test_get_event_series_reminder_attachments(self):
        c = self._client()
        detail = {"subject": "S", "type": "occurrence", "seriesMasterId": "M",
                  "isReminderOn": True, "reminderMinutesBeforeStart": 10,
                  "hasAttachments": True, "isOrganizer": True,
                  "attendees": [{"emailAddress": {"address": "a@x.com"}}],
                  "originalStartTimeZone": "Europe/Vienna"}
        master = {"recurrence": {"pattern": {"type": "daily", "interval": 1},
                                 "range": {"type": "noEnd"}}}
        with unittest.mock.patch.object(c, "_get", side_effect=[detail, master]), \
                unittest.mock.patch.object(c, "_get_all", return_value=[
                    {"id": "A1", "name": "x.pdf", "size": 5,
                     "@odata.type": "#microsoft.graph.fileAttachment"},
                    {"id": "A2", "name": "logo.png", "isInline": True}]):
            ev = c.get_event("E")
        self.assertEqual(ev["series_id"], "M")
        self.assertEqual(ev["recurrence"]["freq"], "daily")
        self.assertEqual(ev["reminder"], 10)
        self.assertEqual([a["id"] for a in ev["attachments"]], ["A1"])
        self.assertTrue(ev["can_cancel"])
        self.assertFalse(ev["can_respond"])  # you organize it

    def test_all_day_slot_ignores_zone_shift(self):
        slot = GraphClient._event_slot("2026-07-01T00:00:00Z", True, "America/New_York")
        self.assertEqual(slot["dateTime"], "2026-07-01T00:00:00")
        self.assertEqual(slot["timeZone"], "America/New_York")


class _GC(GoogleClient):
    def __init__(self):
        super().__init__(lambda scopes: "token")
        self.calls = []
        self.get_payloads = []

    def _get(self, url, scopes):
        self.calls.append(("GET", url, None))
        return self.get_payloads.pop(0) if self.get_payloads else {"items": []}

    def _post(self, url, body, scopes):
        self.calls.append(("POST", url, body))
        return {"id": "new"}

    def _patch(self, url, body, scopes):
        self.calls.append(("PATCH", url, body))
        return {}

    def _delete(self, url, scopes):
        self.calls.append(("DELETE", url, None))


class TestGoogleCalendar(_VienneseClock):
    def test_create_recurring_sends_zone_and_rrule(self):
        gc = _GC()
        gc.create_event(subject="S", start_iso="2026-07-01T07:00:00Z",
                        end_iso="2026-07-01T08:00:00Z", recurrence=_REC,
                        reminder=10, show_as="free", private=True, color_id="5",
                        calendar_id="team@group.calendar.google.com")
        _m, url, body = gc.calls[-1]
        self.assertIn("/calendars/team%40group.calendar.google.com/events", url)
        self.assertEqual(body["start"], {"dateTime": "2026-07-01T07:00:00Z",
                                         "timeZone": "Europe/Vienna"})
        self.assertEqual(body["recurrence"], ["RRULE:FREQ=WEEKLY;BYDAY=WE"])
        self.assertEqual(body["reminders"], {"useDefault": False, "overrides": [
            {"method": "popup", "minutes": 10}]})
        self.assertEqual(body["transparency"], "transparent")
        self.assertEqual(body["visibility"], "private")
        self.assertEqual(body["colorId"], "5")

    def test_created_id_wrapped_for_secondary_calendar(self):
        gc = _GC()
        res = gc.create_event(subject="S", start_iso="2026-07-01T07:00:00Z",
                              end_iso="2026-07-01T08:00:00Z", calendar_id="cal@x")
        self.assertTrue(res["id"].startswith("gcal\x1fcal@x\x1f"))

    def test_update_online_adds_meet(self):
        gc = _GC()
        gc.update_event("E", subject="S", start_iso="2026-07-01T07:00:00Z",
                        end_iso="2026-07-01T08:00:00Z", online=True, reminder=-1)
        _m, url, body = gc.calls[-1]
        self.assertIn("conferenceDataVersion=1", url)
        self.assertIn("createRequest", body["conferenceData"])
        self.assertEqual(body["reminders"]["overrides"], [])
        self.assertNotIn("recurrence", body)

    def test_delete_notifies_guests(self):
        gc = _GC()
        gc.delete_event("E")
        self.assertTrue(gc.calls[-1][1].endswith("/events/E?sendUpdates=all"))

    def test_rsvp_comment_and_no_proposals(self):
        gc = _GC()
        gc.get_payloads = [{"attendees": [{"email": "me@x", "self": True},
                                          {"email": "o@x"}]}]
        gc.respond_event("E", "decline", "busy then", True)
        body = gc.calls[-1][2]
        me = next(a for a in body["attendees"] if a.get("self"))
        self.assertEqual((me["responseStatus"], me["comment"]), ("declined", "busy then"))
        with self.assertRaises(GoogleError):
            gc.respond_event("E", "decline", proposed_start_iso="x",
                             proposed_end_iso="y")

    def test_event_from_json_new_fields(self):
        ev = GoogleClient._event_from_json({
            "id": "i1", "summary": "S", "recurringEventId": "m1",
            "transparency": "transparent", "visibility": "private",
            "organizer": {"self": True}, "colorId": "11", "status": "cancelled",
            "start": {"dateTime": "2026-07-01T07:00:00Z"},
            "end": {"dateTime": "2026-07-01T08:00:00Z"},
            "conferenceData": {"entryPoints": [
                {"entryPointType": "video", "uri": "https://zoom.us/j/1"}]}})
        self.assertEqual(ev["series_id"], "m1")
        self.assertTrue(ev["recurring"] and ev["private"] and ev["is_organizer"])
        self.assertEqual(ev["show_as"], "free")
        self.assertTrue(ev["cancelled"])
        self.assertEqual(ev["online_url"], "https://zoom.us/j/1")

    def test_tag_event_colour_and_readonly(self):
        gc = _GC()
        ev = gc._tag_event({"id": "e", "color_id": "11", "series_id": "m",
                            "is_organizer": True},
                           {"id": "hol@x", "name": "Holidays", "color": "#000000",
                            "writable": False})
        self.assertEqual(ev["color"], "#d50000")  # the event's own colour wins
        self.assertEqual(ev["series_id"], "gcal\x1fhol@x\x1fm")
        self.assertFalse(ev["is_organizer"])

    def test_get_event_series_reminder_attachments(self):
        gc = _GC()
        gc.get_payloads = [
            {"id": "i1", "summary": "S", "recurringEventId": "m1",
             "organizer": {"self": True},
             "start": {"dateTime": "2026-07-01T07:00:00Z", "timeZone": "Europe/Vienna"},
             "end": {"dateTime": "2026-07-01T08:00:00Z"},
             "reminders": {"useDefault": False, "overrides": [
                 {"method": "email", "minutes": 60}, {"method": "popup", "minutes": 5}]},
             "attachments": [{"fileUrl": "https://drive/x", "title": "Doc"}]},
            {"recurrence": ["RRULE:FREQ=DAILY;COUNT=3"]},
        ]
        ev = gc.get_event("i1")
        self.assertEqual(ev["series_id"], "m1")
        self.assertEqual(ev["recurrence"]["count"], 3)
        self.assertEqual(ev["reminder"], 5)
        self.assertEqual(ev["attachments"][0]["url"], "https://drive/x")
        self.assertEqual(ev["time_zone"], "Europe/Vienna")
        self.assertFalse(ev["can_propose"])

    def test_search_uses_q_over_shown_calendars(self):
        gc = _GC()
        gc.get_payloads = [{"items": [{"id": "primary", "summary": "Me",
                                       "primary": True, "accessRole": "owner"}]},
                           {"items": [{"id": "h", "summary": "Budget",
                                       "start": {"dateTime": "2026-07-01T07:00:00Z"},
                                       "end": {"dateTime": "2026-07-01T08:00:00Z"}}]}]
        out = gc.search_events("budget")
        self.assertIn("q=budget", gc.calls[-1][1])
        self.assertEqual(out[0]["subject"], "Budget")


if __name__ == "__main__":
    unittest.main()
