# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Headless sweep of the Calendar tab, the event editor and the event-detail
window against a FAKE calendar client (nothing real is touched).

Like ``test_chat_sweep``: the fake is injected into the app's per-account
client cache, views are parented in a never-shown ``Gtk.Window`` (run_async
drops callbacks for unrooted widgets) and ``_pump()`` delivers worker results.
The per-account view prefs file is redirected to a temp dir.
"""

import os
import tempfile
import unittest
import unittest.mock
from datetime import date, datetime, timedelta

import gi_setup  # pins GI versions; exposes AVAILABLE

if gi_setup.AVAILABLE:
    from gi.repository import GLib, Gtk

    from cloudy.core.account_registry import Account
    from cloudy.core.cache import MemoryCache
    from cloudy.widgets import calendar_view
    from cloudy.widgets.calendar_view import CalendarView
    from cloudy.widgets.event_compose import EventForm, EventWindow
    from cloudy.widgets.event_view import build_event_content, build_rsvp_bar
    from cloudy.widgets.event_window import EventDetailWindow
    from cloudy.widgets.month_grid import MonthGrid, TimeGrid, days_for, shift_anchor
    from fakes import FakeRegistry, FakeSettings

_skip = unittest.skipUnless(gi_setup.AVAILABLE,
                            "GTK/Adw typelibs unavailable (headless build)")


def _pump(ms: int = 300) -> None:
    loop = GLib.MainLoop()
    GLib.timeout_add(ms, loop.quit)
    loop.run()


def _walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


class _FakeApp:
    def __init__(self):
        self.settings = FakeSettings()
        self.registry = FakeRegistry()
        self.cache = MemoryCache()
        self.application_id = "io.github.sha5b.Cloudy"
        self.notifier = None
        self._clients = {}

    def get_account_client(self, account):
        return self._clients.get(account.id)

    def set_account_client(self, account, client):
        self._clients[account.id] = client


class _FakeWindow:
    def __init__(self, app):
        self._app = app
        self.toasts = []
        self.opened = []

    def get_application(self):
        return self._app

    def add_toast(self, message):
        self.toasts.append(str(message))

    def open_uri(self, uri):
        self.opened.append(uri)

    def sign_in_account(self, account):
        pass


def _today_at(hour, minute=0, days=0):
    d = date.today() + timedelta(days=days)
    return datetime(d.year, d.month, d.day, hour, minute).strftime("%Y-%m-%dT%H:%M:%S")


class FakeCalendarClient:
    def __init__(self):
        self.events = [
            {"id": "e1", "subject": "Standup", "start": _today_at(9),
             "end": _today_at(9, 30), "all_day": False, "location": "Room 1",
             "is_organizer": True, "calendar_id": "c1", "calendar": "Work",
             "color": "#ff8800", "recurring": True, "series_id": "S1"},
            {"id": "e2", "subject": "Overlap", "start": _today_at(9, 15),
             "end": _today_at(10), "all_day": False, "is_organizer": False,
             "response": "notResponded", "calendar_id": "c1"},
            {"id": "e3", "subject": "Holiday", "start": date.today().isoformat(),
             "end": date.today().isoformat(), "all_day": True,
             "calendar_id": "c2", "calendar": "Holidays", "color": "#00aa00"},
        ]
        self.updates = []
        self.created = []
        self.responses = []
        self.deleted = []
        self.cancelled = []
        self.searched = []
        self.detail = {
            "id": "e1", "subject": "Standup", "start": _today_at(9),
            "end": _today_at(9, 30), "all_day": False, "location": "Room 1",
            "organizer": "Me", "attendees": [
                {"name": "Ann", "email": "ann@x.com", "response": "accepted",
                 "type": "required"},
                {"name": "Bob", "email": "bob@x.com", "response": "none",
                 "type": "optional"}],
            "body": "Agenda", "body_html": False, "is_organizer": True,
            "can_respond": False, "recurring": True, "series_id": "S1",
            "series_master": False,
            "recurrence": {"freq": "daily", "interval": 1, "end": "never",
                           "until": "", "count": 0},
            "reminder": 15, "show_as": "busy", "private": False,
            "categories": ["Blue"], "attachments": [
                {"id": "a1", "name": "doc.pdf", "size": 2048,
                 "content_type": "application/pdf", "downloadable": True}],
            "can_cancel": True, "can_forward": True, "provider": "microsoft",
        }

    def list_events(self, start_iso, end_iso, **_kw):
        return [dict(e) for e in self.events]

    def list_calendars(self):
        return [{"id": "c1", "name": "Work", "default": True, "color": "#ff8800",
                 "writable": True},
                {"id": "c2", "name": "Holidays", "color": "#00aa00",
                 "writable": False}]

    def get_event(self, event_id):
        d = dict(self.detail)
        d["id"] = event_id
        if event_id == "S1":
            d.update(series_master=True, series_id="S1")
        return d

    def update_event(self, event_id, **fields):
        self.updates.append((event_id, fields))
        return {}

    def create_event(self, **fields):
        self.created.append(fields)
        return {"id": "new"}

    def respond_event(self, event_id, action, comment="", send=True, **kw):
        self.responses.append((event_id, action, comment, send, kw))

    def delete_event(self, event_id):
        self.deleted.append(event_id)

    def cancel_event(self, event_id, comment=""):
        self.cancelled.append((event_id, comment))

    def search_events(self, query, **_kw):
        self.searched.append(query)
        return [dict(self.events[0])]

    def get_schedule(self, emails, start, end, interval):
        return {e.lower(): {"view": "0022000000" * 4, "error": ""} for e in emails}


class _Base(unittest.TestCase):
    def setUp(self):
        Gtk.init_check()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = unittest.mock.patch.object(
            calendar_view, "_prefs_path",
            lambda: os.path.join(self._tmp.name, "calendar-view.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        # The fake app isn't a Gtk.Application; windows register with it.
        patcher = unittest.mock.patch.object(Gtk.Window, "set_application",
                                             lambda *_a: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = _FakeApp()
        self.window = _FakeWindow(self.app)
        self.client = FakeCalendarClient()
        self.account = Account.from_dict(
            {"id": "ms-1", "display_name": "me@corp.com",
             "provider": "microsoft", "signed_in": True})
        self.app.set_account_client(self.account, self.client)


@_skip
class TestCalendarViewSweep(_Base):
    def setUp(self):
        super().setUp()
        self.view = CalendarView(self.window, self.account)
        self.host = Gtk.Window()
        self.host.set_child(self.view)
        _pump()

    def test_loads_events_and_calendars(self):
        self.assertEqual(len(self.view._events), 3)
        self.assertEqual(len(self.view._calendars), 2)
        self.assertTrue(self.view._cal_btn.get_visible())

    def test_hiding_a_calendar_filters_grid_and_agenda_and_persists(self):
        self.view._hidden.add("c2")
        self.view._render(self.view._events)
        shown = [r._ev["id"] for r in _rows(self.view)]
        self.assertNotIn("e3", shown)
        self.view._save_prefs(hidden=["c2"])
        self.assertEqual(calendar_view._load_prefs()["ms-1"]["hidden"], ["c2"])

    def test_every_mode_renders(self):
        for mode in ("day", "workweek", "week", "month"):
            self.view._grid.set_mode(mode)
            _pump(50)
            self.assertEqual(self.view._grid.get_mode(), mode)
        self.assertEqual(calendar_view._load_prefs()["ms-1"]["mode"], "month")

    def test_mode_restored_from_prefs(self):
        self.view._save_prefs(mode="week")
        view = CalendarView(self.window, self.account)
        self.assertEqual(view._grid.get_mode(), "week")

    def test_move_event_patches_and_reloads(self):
        ev = next(e for e in self.view._events if e["id"] == "e1")
        start = datetime.fromisoformat(ev["start"]) + timedelta(hours=2)
        self.view._move_event(ev, start, start + timedelta(minutes=30), False)
        _pump()
        eid, fields = self.client.updates[-1]
        self.assertEqual(eid, "e1")
        self.assertEqual(fields["subject"], "Standup")
        self.assertFalse(fields["all_day"])
        self.assertTrue(fields["start_iso"].endswith("Z"))

    def test_server_search_shows_hits_until_cleared(self):
        self.view._search.set_text("stand")
        self.view._on_search_activate(self.view._search)
        _pump()
        self.assertEqual(self.client.searched, ["stand"])
        self.assertIsNotNone(self.view._search_results)
        self.assertEqual([r._ev["id"] for r in _rows(self.view)], ["e1"])
        self.view._search.set_text("")
        self.view._on_search_changed(self.view._search)
        self.assertIsNone(self.view._search_results)
        self.assertEqual(len(_rows(self.view)), 3)

    def test_create_at_prefills_editor(self):
        start = datetime.combine(date.today(), datetime.min.time()).replace(hour=14)
        with unittest.mock.patch.object(EventWindow, "present"):
            self.view._create_at(start, start + timedelta(minutes=45))


def _rows(view):
    return [r for r in _walk(view._list)
            if isinstance(r, Gtk.ListBoxRow) and getattr(r, "_ev", None) is not None]


@_skip
class TestTimeGrid(_Base):
    def test_days_for_modes(self):
        thu = date(2026, 10, 15)
        self.assertEqual(days_for("day", thu), [thu])
        self.assertEqual(days_for("workweek", thu)[0], date(2026, 10, 12))
        self.assertEqual(len(days_for("workweek", thu)), 5)
        self.assertEqual(days_for("week", thu)[-1], date(2026, 10, 18))

    def test_shift_anchor(self):
        self.assertEqual(shift_anchor("month", date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(shift_anchor("week", date(2026, 1, 31), -1), date(2026, 1, 24))
        self.assertEqual(shift_anchor("day", date(2026, 12, 31), 1), date(2027, 1, 1))

    def test_month_range_contains_every_week_of_the_month(self):
        grid = MonthGrid(modes=True)
        grid.set_date(date(2026, 6, 30))
        first, last = grid.visible_range()
        for d in days_for("week", date(2026, 6, 30)):
            self.assertTrue(first <= d.isoformat() <= last)

    def test_draw_and_drag_move(self):
        moved = []
        tg = TimeGrid(on_move=lambda ev, s, e, a: moved.append((ev["id"], s, e, a)))
        host = Gtk.Window(default_width=700, default_height=600)
        host.set_child(tg)
        host.present()
        self.addCleanup(host.destroy)
        tg.set_days([date.today()], self.client.events)
        _pump(200)
        width = tg._canvas.get_width()
        self.assertGreater(width, 0)
        self.assertTrue(tg._hits, "events were laid out and hit-testable")
        x, y, w, h, ev, _col = next(hit for hit in tg._hits if hit[4]["id"] == "e1")
        tg._on_drag_begin(None, x + w / 2, y + 2)
        tg._on_drag_update(None, 0, 48)  # one hour down
        tg._on_drag_end(None, 0, 48)
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0][1].hour, 10)

    def test_invite_is_not_draggable(self):
        moved = []
        opened = []
        tg = TimeGrid(on_move=lambda *a: moved.append(a), on_event=opened.append)
        host = Gtk.Window(default_width=700, default_height=600)
        host.set_child(tg)
        host.present()
        self.addCleanup(host.destroy)
        tg.set_days([date.today()], self.client.events)
        _pump(200)
        x, y, w, h, ev, _col = next(hit for hit in tg._hits if hit[4]["id"] == "e2")
        tg._on_drag_begin(None, x + w / 2, y + 2)
        tg._on_drag_update(None, 0, 48)
        tg._on_drag_end(None, 0, 48)
        self.assertEqual(moved, [])
        self.assertEqual([e["id"] for e in opened], ["e2"])  # a click instead


@_skip
class TestEventForm(_Base):
    def test_create_collects_all_fields(self):
        start = datetime(2026, 7, 1, 10, 0)
        form = EventForm(provider="microsoft", mode="create",
                         initial={"start_dt": start, "end_dt": start + timedelta(hours=1)},
                         calendars=[dict(c, writable=True)
                                    for c in self.client.list_calendars()])
        form._subject.set_text("Planning")
        form._repeat.set_selected(form._freqs.index("weekly"))
        form._reminder.set_selected(form._reminder_values.index(30))
        form._show_as.set_selected(form._show_as_values.index("oof"))
        form._private.set_active(True)
        form._categories.set_text("Red, Blue")
        form._add_required.set_text("a@x.com; b@x.com")
        form._add_optional.set_text("c@x.com")
        fields = form.collect()
        self.assertIsInstance(fields, dict)
        self.assertEqual(fields["recurrence"]["freq"], "weekly")
        self.assertEqual(fields["recurrence"]["days"], ["wednesday"])
        self.assertEqual(fields["reminder"], 30)
        self.assertEqual(fields["show_as"], "oof")
        self.assertTrue(fields["private"])
        self.assertEqual(fields["categories"], ["Red", "Blue"])
        self.assertEqual([a["type"] for a in fields["attendees"]],
                         ["required", "required", "optional"])
        self.assertEqual(fields["calendar_id"], "c1")  # the default calendar
        self.assertFalse(fields["all_day"])

    def test_untouched_edit_sends_no_optional_changes(self):
        form = EventForm(provider="microsoft", mode="edit",
                         initial=self.client.get_event("e1"))
        fields = form.collect()
        self.assertIsNone(fields["recurrence"])  # occurrence: never rewritten
        self.assertIsNone(fields["reminder"])
        self.assertIsNone(fields["show_as"])
        self.assertIsNone(fields["private"])
        self.assertIsNone(fields["categories"])
        self.assertIsNone(fields["online"])
        self.assertEqual(fields["attendees"],
                         [{"email": "ann@x.com", "type": "required"},
                          {"email": "bob@x.com", "type": "optional"}])
        self.assertEqual(fields["body"], "")  # untouched description isn't re-sent

    def test_untouched_series_edit_keeps_recurrence(self):
        form = EventForm(provider="microsoft", mode="series",
                         initial=self.client.get_event("S1"))
        self.assertIsNone(form.collect()["recurrence"])

    def test_graph_all_day_exclusive_end_round_trips(self):
        form = EventForm(provider="microsoft", mode="edit", initial={
            "subject": "Trip", "all_day": True,
            "start": "2026-06-10T00:00:00.0000000",
            "end": "2026-06-13T00:00:00.0000000"})
        self.assertEqual(form._end_date.get_date(), date(2026, 6, 12))  # inclusive
        fields = form.collect()
        self.assertEqual(fields["start_iso"][:10], "2026-06-10")
        self.assertEqual(fields["end_iso"][:10], "2026-06-13")      # exclusive

    def test_google_all_day_inclusive_end_round_trips(self):
        form = EventForm(provider="google", mode="edit", initial={
            "subject": "Trip", "all_day": True,
            "start": "2026-06-10", "end": "2026-06-12"})
        fields = form.collect()
        self.assertEqual(fields["end_iso"][:10], "2026-06-13")

    def test_end_before_start_rejected(self):
        form = EventForm(provider="google", initial={"subject": "x"})
        form._subject.set_text("x")
        form._end_date.set_date(form._start_date.get_date() - timedelta(days=1))
        self.assertIsInstance(form.collect(), str)

    def test_moving_start_keeps_duration(self):
        start = datetime(2026, 7, 1, 10, 0)
        form = EventForm(provider="google", initial={
            "start_dt": start, "end_dt": start + timedelta(minutes=90)})
        form._start_time.set_text("13:00")
        self.assertEqual(form._end_time.get_text(), "14:30")

    def test_availability_and_next_free_slot(self):
        start = datetime(2026, 7, 1, 7, 0)
        form = EventForm(provider="microsoft", initial={
            "start_dt": start, "end_dt": start + timedelta(minutes=30)},
            schedule_fn=self.client.get_schedule, self_email="me@corp.com")
        host = Gtk.Window()
        host.set_child(form)
        form._add_required.set_text("ann@x.com")
        form._check_availability()
        _pump()
        self.assertEqual(len(form._avail_areas), 2)
        views = ["0022000000" * 4] * 2
        form._next_free(views)
        # 07:00 = slot 2 is busy (view chars 2,3) → next free is slot 4 = 08:00.
        self.assertEqual(form._start_time.get_text(), "08:00")


@_skip
class TestEventDetail(_Base):
    def _win(self, eid="e1"):
        win = EventDetailWindow(self.window, self.account, eid)
        _pump()
        return win

    def test_detail_renders_and_edit_saves_occurrence(self):
        win = self._win()
        self.assertTrue(win._is_occurrence())
        self.assertTrue(win._forward_btn.get_visible())
        win._edit_scope_chosen("one")
        win._form._subject.set_text("Standup (moved)")
        win._on_save_clicked(None)
        _pump()
        eid, fields = self.client.updates[-1]
        self.assertEqual(eid, "e1")
        self.assertEqual(fields["subject"], "Standup (moved)")
        self.assertNotIn("calendar_id", fields)

    def test_edit_series_targets_master(self):
        win = self._win()
        win._edit_scope_chosen("all")
        _pump()
        self.assertEqual(win._edit_target, "S1")
        win._on_save_clicked(None)
        _pump()
        self.assertEqual(self.client.updates[-1][0], "S1")

    def test_cancel_meeting_and_delete_series(self):
        win = self._win()
        win._do_cancel("one", "Sorry")
        _pump()
        self.assertEqual(self.client.cancelled, [("e1", "Sorry")])
        win = self._win()
        win._on_delete_response(None, "all")
        _pump()
        self.assertEqual(self.client.deleted, ["S1"])

    def test_rsvp_with_comment_series_and_proposal(self):
        win = self._win()
        win._on_rsvp("decline", comment="Clash", send=True, series=True,
                     proposed=(datetime(2026, 7, 1, 11), datetime(2026, 7, 1, 12)))
        _pump()
        eid, action, comment, send, kw = self.client.responses[-1]
        self.assertEqual((eid, action, comment, send), ("S1", "decline", "Clash", True))
        self.assertTrue(kw["proposed_start_iso"].endswith("Z"))

    def test_rich_rsvp_bar_and_content_build(self):
        got = []
        bar = build_rsvp_bar("none", lambda a, **kw: got.append((a, kw)), rich=True,
                             can_propose=True, series=True,
                             start=_today_at(9), end=_today_at(10))
        buttons = [w for w in _walk(bar) if isinstance(w, Gtk.Button)
                   and w.get_label() == "Tentative"]
        buttons[0].emit("clicked")
        self.assertEqual(got[0][0], "tentativelyAccept")
        self.assertIn("comment", got[0][1])
        legacy = []
        bar = build_rsvp_bar("none", legacy.append)
        [w for w in _walk(bar) if isinstance(w, Gtk.Button)
         and w.get_label() == "Accept"][0].emit("clicked")
        self.assertEqual(legacy, ["accept"])  # the Mail invite bar is unchanged
        ev = dict(self.client.detail, cancelled=True, can_respond=True)
        build_event_content(ev, on_rsvp=lambda *a, **k: None,
                            on_attachment=lambda a: None, on_remove=lambda: None)


if __name__ == "__main__":
    unittest.main()
