# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Provider-neutral calendar logic (``widgets/event_time``): recurrence
conversions, time-grid lanes, drag rescheduling, availability, zones.

``event_time`` is GTK-free, so these run even without the GI typelibs."""

import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

from cloudy.widgets import event_time
from cloudy.widgets.event_time import (
    assign_lanes,
    can_reschedule,
    day_segments,
    describe_recurrence,
    first_common_free,
    is_long,
    local_naive_to_zone,
    local_to_utc_iso,
    make_recurrence,
    parse_naive,
    recurrence_from_graph,
    recurrence_from_rrule,
    recurrence_to_graph,
    recurrence_to_rrule,
    reminder_label,
    reschedule,
    utc_iso_in_zone,
)

WED = date(2026, 7, 1)  # a Wednesday


class TestRecurrence(unittest.TestCase):
    def test_make_none(self):
        self.assertIsNone(make_recurrence("none", WED))

    def test_weekly_uses_start_weekday(self):
        rec = make_recurrence("weekly", WED, interval=2)
        self.assertEqual(rec["days"], ["wednesday"])
        g = recurrence_to_graph(rec, WED, "Europe/Vienna")
        self.assertEqual(g["pattern"], {"type": "weekly", "interval": 2,
                                        "daysOfWeek": ["wednesday"],
                                        "firstDayOfWeek": "monday"})
        self.assertEqual(g["range"], {"type": "noEnd", "startDate": "2026-07-01",
                                      "recurrenceTimeZone": "Europe/Vienna"})
        self.assertEqual(recurrence_to_rrule(rec, WED, all_day=False),
                         ["RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=WE"])

    def test_end_values_only_for_the_chosen_end(self):
        rec = make_recurrence("daily", WED, end="never", until=date(2026, 9, 1),
                              count=5)
        self.assertEqual((rec["until"], rec["count"]), ("", 0))
        rec = make_recurrence("daily", WED, end="count", count=5)
        self.assertEqual(recurrence_to_graph(rec, WED)["range"],
                         {"type": "numbered", "startDate": "2026-07-01",
                          "numberOfOccurrences": 5})
        self.assertEqual(recurrence_to_rrule(rec, WED, all_day=False),
                         ["RRULE:FREQ=DAILY;COUNT=5"])

    def test_until_matches_dtstart_value_type(self):
        rec = make_recurrence("monthly", WED, end="date", until=date(2026, 12, 31))
        self.assertEqual(recurrence_to_rrule(rec, WED, all_day=True),
                         ["RRULE:FREQ=MONTHLY;BYMONTHDAY=1;UNTIL=20261231"])
        self.assertEqual(recurrence_to_rrule(rec, WED, all_day=False),
                         ["RRULE:FREQ=MONTHLY;BYMONTHDAY=1;UNTIL=20261231T235959Z"])
        self.assertEqual(recurrence_to_graph(rec, WED)["range"]["endDate"],
                         "2026-12-31")

    def test_weekdays_and_yearly(self):
        rec = make_recurrence("weekdays", WED)
        self.assertEqual(recurrence_to_graph(rec, WED)["pattern"]["daysOfWeek"],
                         ["monday", "tuesday", "wednesday", "thursday", "friday"])
        rec = make_recurrence("yearly", WED)
        self.assertEqual(recurrence_to_graph(rec, WED)["pattern"],
                         {"type": "absoluteYearly", "interval": 1,
                          "dayOfMonth": 1, "month": 7})

    def test_graph_round_trip(self):
        for freq in ("daily", "weekdays", "weekly", "monthly", "yearly"):
            rec = make_recurrence(freq, WED, interval=3, end="count", count=4)
            back = recurrence_from_graph(recurrence_to_graph(rec, WED))
            for key in ("freq", "interval", "end", "count", "until"):
                self.assertEqual(back[key], rec[key], (freq, key))

    def test_rrule_round_trip_keeps_exdates(self):
        lines = ["RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;UNTIL=20261231T235959Z",
                 "EXDATE;TZID=Europe/Vienna:20260715T090000"]
        rec = recurrence_from_rrule(lines)
        self.assertEqual(rec["freq"], "weekdays")
        self.assertEqual(rec["until"], "2026-12-31")
        self.assertEqual(recurrence_to_rrule(rec, WED, all_day=False)[1:], lines[1:])

    def test_unexpressible_patterns_are_custom(self):
        self.assertEqual(recurrence_from_rrule(
            ["RRULE:FREQ=MONTHLY;BYDAY=2TU"])["freq"], "custom")
        rec = recurrence_from_graph({"pattern": {
            "type": "relativeMonthly", "interval": 1, "index": "second",
            "daysOfWeek": ["tuesday"]}, "range": {"type": "noEnd"}})
        self.assertEqual(rec["freq"], "custom")
        self.assertIn("second", describe_recurrence(rec))
        self.assertIsNone(recurrence_from_graph(None))
        self.assertIsNone(recurrence_from_rrule([]))

    def test_describe(self):
        self.assertEqual(describe_recurrence(make_recurrence("daily", WED)), "Daily")
        self.assertEqual(describe_recurrence(make_recurrence(
            "weekly", WED, interval=2, end="count", count=6)),
            "Every 2 weeks on Wednesday, 6 times")
        self.assertIn("until 31 Dec 2026", describe_recurrence(make_recurrence(
            "monthly", WED, end="date", until=date(2026, 12, 31))))


class TestLanes(unittest.TestCase):
    def _ev(self, eid, start, end, **kw):
        return {"id": eid, "start": f"2026-07-01T{start}:00",
                "end": f"2026-07-01T{end}:00", **kw}

    def test_overlaps_share_lanes(self):
        evs = [self._ev("a", "09:00", "10:00"), self._ev("b", "09:30", "10:30"),
               self._ev("c", "11:00", "12:00")]
        out = {e["id"]: (lane, lanes) for e, _s, _e, lane, lanes
               in assign_lanes(day_segments(evs, WED))}
        self.assertEqual(out["a"], (0, 2))
        self.assertEqual(out["b"], (1, 2))
        self.assertEqual(out["c"], (0, 1))

    def test_lane_reuse_within_cluster(self):
        evs = [self._ev("a", "09:00", "12:00"), self._ev("b", "09:00", "10:00"),
               self._ev("c", "10:00", "11:00")]
        out = {e["id"]: (lane, lanes) for e, _s, _e, lane, lanes
               in assign_lanes(day_segments(evs, WED))}
        self.assertEqual(out["a"], (0, 2))
        self.assertEqual(out["c"], (1, 2))  # reuses b's freed lane

    def test_overnight_event_split_per_day(self):
        ev = {"id": "x", "start": "2026-07-01T22:00:00", "end": "2026-07-02T02:00:00"}
        self.assertEqual(day_segments([ev], WED)[0][1:], (22 * 60, 24 * 60))
        self.assertEqual(day_segments([ev], date(2026, 7, 2))[0][1:], (0, 120))

    def test_long_events_go_to_the_all_day_strip(self):
        self.assertTrue(is_long({"start": "2026-07-01", "end": "2026-07-01",
                                 "all_day": True}))
        self.assertTrue(is_long({"start": "2026-07-01T09:00:00",
                                 "end": "2026-07-02T09:00:00"}))
        self.assertFalse(is_long(self._ev("a", "09:00", "10:00")))
        self.assertEqual(day_segments([{"start": "2026-07-01", "all_day": True}],
                                      WED), [])

    def test_zero_length_event_drawn_at_minimum(self):
        seg = day_segments([self._ev("z", "09:00", "09:00")], WED)
        self.assertEqual(seg[0][1:], (540, 555))


class TestReschedule(unittest.TestCase):
    def test_move_timed(self):
        ev = {"start": "2026-07-01T09:00:00.0000000", "end": "2026-07-01T10:00:00"}
        s, e, all_day = reschedule(ev, days=1, minutes=30)
        self.assertEqual((s, e, all_day), (datetime(2026, 7, 2, 9, 30),
                                           datetime(2026, 7, 2, 10, 30), False))

    def test_resize_has_a_floor(self):
        ev = {"start": "2026-07-01T09:00:00", "end": "2026-07-01T10:00:00"}
        self.assertEqual(reschedule(ev, end_minutes=-120)[1],
                         datetime(2026, 7, 1, 9, 15))

    def test_all_day_google_inclusive_becomes_exclusive(self):
        ev = {"start": "2026-07-01", "end": "2026-07-02", "all_day": True}
        s, e, all_day = reschedule(ev, days=2)
        self.assertTrue(all_day)
        self.assertEqual((s.date(), e.date()), (date(2026, 7, 3), date(2026, 7, 5)))

    def test_all_day_graph_exclusive_kept(self):
        ev = {"start": "2026-07-01T00:00:00", "end": "2026-07-03T00:00:00",
              "all_day": True}
        s, e, _a = reschedule(ev, days=-1)
        self.assertEqual((s.date(), e.date()), (date(2026, 6, 30), date(2026, 7, 2)))

    def test_can_reschedule(self):
        self.assertTrue(can_reschedule({"id": "e", "is_organizer": True}))
        self.assertFalse(can_reschedule({"id": "e", "is_organizer": False}))
        self.assertFalse(can_reschedule({"id": "group:g:e", "is_organizer": True}))
        self.assertFalse(can_reschedule({"id": "e", "is_organizer": True,
                                         "cancelled": True}))


class TestAvailability(unittest.TestCase):
    def test_first_common_free(self):
        views = ["0022000000", "0000220000"]
        self.assertEqual(first_common_free(views, 0, 2), 0)
        self.assertEqual(first_common_free(views, 1, 2), 6)
        self.assertIsNone(first_common_free(views, 9, 2))
        self.assertIsNone(first_common_free([], 0, 1))

    def test_unknown_tail_not_free(self):
        self.assertIsNone(first_common_free(["000", "0"], 1, 1))


class TestZonesAndLabels(unittest.TestCase):
    def setUp(self):
        self._orig = event_time.local_tz_key
        event_time.local_tz_key = lambda: "Europe/Vienna"

    def tearDown(self):
        event_time.local_tz_key = self._orig

    def test_explicit_zone_conversion(self):
        # 09:00 in New York (EDT, UTC-4) = 13:00 UTC.
        self.assertEqual(local_to_utc_iso(datetime(2026, 7, 1, 9), all_day=False,
                                          tz="America/New_York"),
                         "2026-07-01T13:00:00Z")
        self.assertEqual(utc_iso_in_zone("2026-07-01T13:00:00Z", "America/New_York"),
                         datetime(2026, 7, 1, 9))

    def test_unknown_zone_falls_back_to_local(self):
        self.assertEqual(local_to_utc_iso(datetime(2026, 7, 1, 12), all_day=False,
                                          tz="W. Europe Standard Time"),
                         "2026-07-01T10:00:00Z")

    def test_local_naive_to_zone(self):
        self.assertEqual(local_naive_to_zone(datetime(2026, 7, 1, 15), "UTC"),
                         datetime(2026, 7, 1, 13))
        self.assertEqual(event_time.zone_for(None), ZoneInfo("Europe/Vienna"))

    def test_parse_naive(self):
        self.assertEqual(parse_naive("2026-07-01"), datetime(2026, 7, 1))
        self.assertEqual(parse_naive("2026-07-01T09:00:00.0000000"),
                         datetime(2026, 7, 1, 9))
        self.assertIsNone(parse_naive("garbage"))

    def test_reminder_labels(self):
        self.assertEqual(reminder_label(None), "Default")
        self.assertEqual(reminder_label(-1), "None")
        self.assertEqual(reminder_label(15), "15 minutes before")
        self.assertEqual(reminder_label(60), "1 hour before")
        self.assertEqual(reminder_label(1440), "1 day before")
        self.assertEqual(reminder_label(10080), "1 week before")


if __name__ == "__main__":
    unittest.main()
