# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Event editor for the Calendar surface.

:class:`EventForm` is the ONE editor form, shared by the new-event window
(:class:`EventWindow`, a non-modal ``editor_window.EditorWindow`` — same
convention as compose) and the inline edit mode of the event-detail window
(``event_window``). It collects:

* title, target calendar (create), all-day, start/end **date + time**
  (multi-day events), the **time zone** the wall clock is in;
* **repeat** (daily / weekdays / weekly / monthly / yearly, every N, ending
  never / on a date / after N times) — create, a single event, or a series;
* location, **online meeting** (Teams / Meet), **reminder**, **show as**,
  **private**, Outlook **categories** / Google event **color**;
* required + optional **attendees**, with a free/busy **availability** strip
  (Microsoft ``getSchedule``) and "next free slot";
* **attachments** (Microsoft) and a **rich-text description**.

Provider-specific rows only appear for the provider that supports them
(``provider=None`` — the system ``.ics`` handler — shows the common subset).
``collect()`` returns the ``create_event``/``update_event`` keyword fields:
times as UTC ISO-8601, the optional fields as ``None`` when untouched.
Also exposes :func:`parse_ics` for opening ``.ics`` invitations.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk, Pango

from .editor_window import EditorWindow
from .event_time import (
    GOOGLE_EVENT_COLORS,
    REMINDERS,
    SHOW_AS,
    all_time_zones,
    describe_recurrence,
    first_common_free,
    local_naive_to_zone,
    local_to_utc_iso,
    local_tz_key,
    make_recurrence,
    parse_hhmm,
    parse_naive,
    reminder_label,
    show_as_label,
    valid_zone,
)
from .format import esc
from .source_nav import friendly_error, run_async


def _ics_dt(value: str) -> datetime | None:
    """A basic-format iCalendar date/date-time as a naive *local* datetime for
    prefilling the form (a trailing ``Z`` is converted from UTC)."""
    from datetime import timezone

    txt = (value or "").strip()
    try:
        if "T" not in txt:
            return datetime.strptime(txt, "%Y%m%d")
        utc = txt.endswith("Z")
        dt = datetime.strptime(txt.rstrip("Z"), "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    if utc:
        dt = dt.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    return dt


def parse_ics(path: str) -> dict:
    """VEVENT reader for the system ``.ics`` handler, backed by
    ``core.ics.parse_invite`` (full RFC 5545 line unfolding + escaping — the
    previous line-by-line reader truncated folded SUMMARY/DESCRIPTION values,
    which real Outlook/Google invites always contain)."""
    from ..core import ics

    with open(path, encoding="utf-8", errors="replace") as fh:
        invite = ics.parse_invite(fh.read())
    if not invite:
        return {}
    return {
        "subject": invite.get("summary", ""),
        "location": invite.get("location", ""),
        "body": invite.get("description", ""),
        "all_day": invite.get("all_day", False),
        "start_dt": _ics_dt(invite.get("dtstart", "")),
        # NB: for an all-day VEVENT this is the EXCLUSIVE DTEND (RFC 5545);
        # EventForm steps it back to the inclusive last day.
        "end_dt": _ics_dt(invite.get("dtend", "")),
    }


# -- small widgets ------------------------------------------------------------
class DateButton(Adw.Bin):
    """A compact date picker: a flat button showing the date that pops a
    ``Gtk.Calendar``. ``on_changed(date)`` fires on a user pick."""

    __gtype_name__ = "CloudyDateButton"

    def __init__(self, day: date | None = None, on_changed=None):
        super().__init__(valign=Gtk.Align.CENTER)
        self._on_changed = on_changed
        self._date = day or date.today()
        self._cal = Gtk.Calendar()
        self._pop = Gtk.Popover(child=self._cal)
        self._btn = Gtk.MenuButton(popover=self._pop)
        self._btn.set_always_show_arrow(False)
        self.set_child(self._btn)
        self._syncing = False
        self._cal.connect("day-selected", self._on_day)
        self.set_date(self._date)

    def get_date(self) -> date:
        return self._date

    def set_date(self, day: date) -> None:
        self._date = day
        self._btn.set_label(day.strftime("%a %-d %b %Y"))
        self._syncing = True
        self._cal.select_day(GLib.DateTime.new_local(day.year, day.month, day.day,
                                                     12, 0, 0))
        self._syncing = False

    def _on_day(self, cal) -> None:
        if self._syncing:
            return
        g = cal.get_date()
        self._date = date(g.get_year(), g.get_month(), g.get_day_of_month())
        self._btn.set_label(self._date.strftime("%a %-d %b %Y"))
        self._pop.popdown()
        if self._on_changed is not None:
            self._on_changed(self._date)


def _time_entry(text: str) -> Gtk.Entry:
    entry = Gtk.Entry(text=text, width_chars=5, max_width_chars=5, max_length=5,
                      placeholder_text=_("HH:MM"), valign=Gtk.Align.CENTER,
                      input_purpose=Gtk.InputPurpose.DIGITS)
    entry.add_css_class("cloudy-time-entry")
    return entry


def split_addresses(text: str) -> list[str]:
    """Comma/semicolon/space separated addresses → the ones that look like
    email addresses (a stray word can't become a bogus attendee)."""
    return [a for a in re.split(r"[,;\s]+", text or "") if "@" in a]


def _strip_inline_images(body: str) -> tuple[str, bool]:
    """Drop ``cid:`` images (event bodies can't carry inline parts)."""
    cleaned, n = re.subn(r"<img\b[^>]*\bsrc=\"cid:[^\"]*\"[^>]*>", "", body or "")
    return cleaned, bool(n)


_AVAIL_START_H, _AVAIL_END_H, _AVAIL_STEP = 6, 22, 30  # strip window + interval
_AVAIL_COLORS = {"1": (0.55, 0.65, 0.85), "2": (0.20, 0.42, 0.80),
                 "3": (0.55, 0.30, 0.70), "4": (0.50, 0.70, 0.75)}


class EventForm(Gtk.Box):
    """The shared editor form. ``mode`` is ``create`` | ``edit`` (one event,
    or one occurrence of a series) | ``series`` (the whole series)."""

    __gtype_name__ = "CloudyEventForm"

    def __init__(self, *, provider: str | None = None, initial: dict | None = None,
                 mode: str = "create", calendars: list | None = None,
                 on_calendar: str = "", schedule_fn=None, self_email: str = "",
                 attachment_picker: bool | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                         margin_top=12, margin_bottom=12, margin_start=12,
                         margin_end=12)
        self._provider = provider
        self._mode = mode
        self._init = dict(initial or {})
        self._schedule_fn = schedule_fn
        self._self_email = self_email
        self._calendars = [c for c in (calendars or []) if c.get("writable", True)]
        self._new_files: list[dict] = []
        self._removed_attachments: list[str] = []
        self._attendees: list[dict] = [
            {"email": a.get("email", ""), "name": a.get("name", ""),
             "type": a.get("type") or "required"}
            for a in (self._init.get("attendees") or [])
            if isinstance(a, dict) and a.get("email")]
        ms = provider == "microsoft"
        recurring_occurrence = (mode == "edit" and bool(self._init.get("recurring"))
                                and not self._init.get("series_master"))

        start, end, all_day, tz = self._initial_times()
        self._duration = max(end - start, timedelta(minutes=15)) \
            if not all_day else timedelta(hours=1)

        # -- when -------------------------------------------------------------
        when = Adw.PreferencesGroup(
            description=esc(_("On %s") % on_calendar) if on_calendar else None)
        self._subject = Adw.EntryRow(title=_("Title"))
        self._subject.set_text(self._init.get("subject", "") or "")
        when.add(self._subject)

        self._cal_row = None
        if mode == "create" and len(self._calendars) > 1:
            self._cal_row = Adw.ComboRow(
                title=_("Calendar"),
                model=Gtk.StringList.new([c.get("name") or c.get("id", "")
                                          for c in self._calendars]))
            default = next((i for i, c in enumerate(self._calendars)
                            if c.get("default") or c.get("primary")), 0)
            self._cal_row.set_selected(default)
            when.add(self._cal_row)

        self._all_day = Adw.SwitchRow(title=_("All day"))
        self._all_day.set_active(all_day)
        when.add(self._all_day)

        self._start_date = DateButton(start.date(), self._on_start_changed)
        self._start_time = _time_entry(start.strftime("%H:%M") if not all_day else "09:00")
        self._start_time.connect("changed", lambda *_a: self._on_start_changed())
        start_row = Adw.ActionRow(title=_("Starts"))
        start_row.add_suffix(self._start_date)
        start_row.add_suffix(self._start_time)
        when.add(start_row)

        self._end_date = DateButton(end.date(), lambda _d: self._on_end_changed())
        self._end_time = _time_entry(end.strftime("%H:%M") if not all_day else "10:00")
        self._end_time.connect("changed", lambda *_a: self._on_end_changed())
        end_row = Adw.ActionRow(title=_("Ends"))
        end_row.add_suffix(self._end_date)
        end_row.add_suffix(self._end_time)
        when.add(end_row)

        zones = all_time_zones()
        self._zones = zones
        self._tz_row = Adw.ComboRow(title=_("Time zone"),
                                    model=Gtk.StringList.new(zones),
                                    enable_search=True)
        self._tz_row.set_expression(
            Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        self._tz_row.set_selected(zones.index(tz) if tz in zones else 0)
        when.add(self._tz_row)
        self._initial_tz = tz

        # -- repeat -------------------------------------------------------------
        self._repeat_rows: list[Gtk.Widget] = []
        self._rec_initial = self._init.get("recurrence")
        self._rec_custom = _not_editable(self._rec_initial, start.date())
        self._freqs = ["none", "daily", "weekdays", "weekly", "monthly", "yearly"]
        if mode == "series":
            self._freqs = self._freqs[1:]  # a series can't be un-repeated here
        labels = {"none": _("Does not repeat"), "daily": _("Daily"),
                  "weekdays": _("Every weekday (Mon–Fri)"), "weekly": _("Weekly"),
                  "monthly": _("Monthly"), "yearly": _("Yearly")}
        self._repeat = Adw.ComboRow(
            title=_("Repeat"),
            model=Gtk.StringList.new([labels[f] for f in self._freqs]))
        self._interval = Adw.SpinRow.new_with_range(1, 99, 1)
        self._interval.set_title(_("Repeat every"))
        self._ends = Adw.ComboRow(title=_("Ends"), model=Gtk.StringList.new(
            [_("Never"), _("On date"), _("After a number of times")]))
        self._until = DateButton(start.date() + timedelta(days=90))
        self._until_row = Adw.ActionRow(title=_("Until"))
        self._until_row.add_suffix(self._until)
        self._count = Adw.SpinRow.new_with_range(1, 999, 1)
        self._count.set_title(_("Occurrences"))
        self._count.set_value(10)
        rec = self._rec_initial if not self._rec_custom else None
        if rec:
            freq = rec.get("freq", "none")
            if freq in self._freqs:
                self._repeat.set_selected(self._freqs.index(freq))
            self._interval.set_value(int(rec.get("interval") or 1))
            self._ends.set_selected({"never": 0, "date": 1, "count": 2}.get(
                rec.get("end", "never"), 0))
            if rec.get("until"):
                try:
                    self._until.set_date(date.fromisoformat(rec["until"]))
                except ValueError:
                    pass
            if rec.get("count"):
                self._count.set_value(int(rec["count"]))
        repeat_group = Adw.PreferencesGroup()
        if recurring_occurrence:
            note = Adw.ActionRow(
                title=_("Editing this occurrence only"),
                subtitle=esc(describe_recurrence(self._rec_initial)
                             or _("Part of a recurring series")))
            note.add_prefix(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
            repeat_group.add(note)
        elif self._rec_custom:
            note = Adw.ActionRow(
                title=_("Repeat"),
                subtitle=esc(_("%s — kept as is") % describe_recurrence(
                    self._rec_initial)))
            repeat_group.add(note)
        else:
            for w in (self._repeat, self._interval, self._ends, self._until_row,
                      self._count):
                repeat_group.add(w)
            self._repeat_rows = [self._interval, self._ends, self._until_row,
                                 self._count]
        for w in (self._repeat, self._ends):
            w.connect("notify::selected", lambda *_a: self._sync_repeat())
        self._interval.connect("notify::value", lambda *_a: self._sync_repeat())

        # -- details ------------------------------------------------------------
        details = Adw.PreferencesGroup()
        self._location = Adw.EntryRow(title=_("Location"))
        self._location.set_text(self._init.get("location", "") or "")
        details.add(self._location)

        already_online = bool(self._init.get("is_online") or self._init.get("online_url"))
        self._online = Adw.SwitchRow(
            title=_("Online meeting"),
            subtitle=_("Add a Teams meeting") if ms else (
                _("Add a Google Meet link") if provider == "google"
                else _("Add a Teams / Google Meet link")))
        self._online.set_active(already_online)
        if already_online and mode != "create":
            self._online.set_sensitive(False)  # providers can't remove it again
            self._online.set_subtitle(_("This event has a meeting link"))
        details.add(self._online)

        self._reminder_values = list(REMINDERS)
        rem_init = self._init.get("reminder") if mode != "create" else None
        if rem_init is not None and rem_init not in self._reminder_values:
            self._reminder_values.append(rem_init)
        self._reminder = Adw.ComboRow(
            title=_("Reminder"),
            model=Gtk.StringList.new([reminder_label(m) for m in self._reminder_values]))
        self._reminder.set_selected(self._reminder_values.index(rem_init))
        self._rem_initial = rem_init
        details.add(self._reminder)

        self._show_as_values = list(SHOW_AS) if ms else ["busy", "free"]
        show_init = self._init.get("show_as") or "busy"
        if show_init not in self._show_as_values:
            show_init = "busy"
        self._show_as = Adw.ComboRow(
            title=_("Show as"),
            model=Gtk.StringList.new([show_as_label(v) for v in self._show_as_values]))
        self._show_as.set_selected(self._show_as_values.index(show_init))
        self._show_initial = show_init
        details.add(self._show_as)

        self._private = Adw.SwitchRow(
            title=_("Private"),
            subtitle=_("Others with access to your calendar see only “busy”"))
        self._private.set_active(bool(self._init.get("private")))
        details.add(self._private)

        self._categories = None
        if ms:
            self._categories = Adw.EntryRow(title=_("Categories (comma-separated)"))
            self._categories.set_text(", ".join(self._init.get("categories") or []))
            details.add(self._categories)

        self._color = None
        self._color_ids = [""] + list(GOOGLE_EVENT_COLORS)
        if provider == "google":
            self._color = Adw.ComboRow(title=_("Color"), model=Gtk.StringList.new(
                [_("Calendar color")] + [n for n, _hex in GOOGLE_EVENT_COLORS.values()]))
            cid = self._init.get("color_id") or ""
            self._color.set_selected(self._color_ids.index(cid)
                                     if cid in self._color_ids else 0)
            details.add(self._color)

        # -- attendees ----------------------------------------------------------
        self._att_group = Adw.PreferencesGroup(
            title=_("Attendees"),
            description=_("Invitations are sent when you save.")
            if mode == "create" else _("Changes re-send the updated invitation."))
        self._add_required = Adw.EntryRow(title=_("Add required attendees"))
        self._add_optional = Adw.EntryRow(title=_("Add optional attendees"))
        self._att_group.add(self._add_required)
        self._att_group.add(self._add_optional)
        self._att_rows: list[Gtk.Widget] = []
        self._rebuild_attendee_rows()

        self._avail_box = None
        if schedule_fn is not None:
            avail_row = Adw.ActionRow(
                title=_("Availability"),
                subtitle=_("Check attendees’ free/busy for the start day"))
            check = Gtk.Button(label=_("Check"), valign=Gtk.Align.CENTER)
            check.connect("clicked", lambda _b: self._check_availability())
            avail_row.add_suffix(check)
            self._att_group.add(avail_row)
            self._avail_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._avail_areas: list[Gtk.DrawingArea] = []

        # -- attachments (Microsoft) -------------------------------------------
        self._files_group = None
        show_files = ms if attachment_picker is None else attachment_picker
        if show_files:
            self._files_group = Adw.PreferencesGroup(title=_("Attachments"))
            add_btn = Gtk.Button(icon_name="mail-attachment-symbolic",
                                 tooltip_text=_("Attach files"))
            add_btn.add_css_class("flat")
            add_btn.connect("clicked", lambda _b: self._pick_files())
            self._files_group.set_header_suffix(add_btn)
            self._file_rows: list[Gtk.Widget] = []
            self._rebuild_file_rows()

        # -- description --------------------------------------------------------
        from .rich_editor import RichTextEditor

        self._body = RichTextEditor()
        self._body.set_size_request(-1, 200)
        body = self._init.get("body", "") or ""
        self._body_was_html = bool(self._init.get("body_html")) and bool(body.strip())
        if body.strip() and not self._body_was_html:
            self._body.set_plain_text(body)
        body_group = Adw.PreferencesGroup(title=_("Description"))
        if self._body_was_html and mode != "create":
            body_group.set_description(_("Leave blank to keep the current "
                                         "(formatted) description."))
        body_group.add(self._body)

        for w in (when, repeat_group, details, self._att_group):
            self.append(w)
        if self._avail_box is not None:
            self.append(self._avail_box)
        if self._files_group is not None:
            self.append(self._files_group)
        self.append(body_group)

        self._all_day.connect("notify::active", lambda *_a: self._sync_all_day())
        self._sync_all_day()
        self._sync_repeat()

    # -- prefill ---------------------------------------------------------------
    def _initial_times(self) -> tuple[datetime, datetime, bool, str]:
        """(start, end, all_day, zone) for the form. All-day ends are shown
        INCLUSIVE (the last day the event covers), whatever the source's
        convention: Graph's exclusive midnight and an .ics/grid exclusive
        ``end_dt`` step back a day; Google's normalized end already is."""
        ini = self._init
        all_day = bool(ini.get("all_day"))
        start = ini.get("start_dt") or parse_naive(ini.get("start", ""))
        end = ini.get("end_dt") or parse_naive(ini.get("end", ""))
        if start is None:
            now = datetime.now().replace(second=0, microsecond=0)
            start = now.replace(minute=0) + timedelta(hours=1)
        if end is None:
            end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
        raw_end = ini.get("end") or ""
        # .ics/grid ``end_dt`` and Graph's midnight end are exclusive.
        exclusive = ("start_dt" in ini) or raw_end.partition("T")[2][:8] == "00:00:00"
        if all_day:
            if exclusive and end.date() > start.date():
                end = end - timedelta(days=1)
            if end.date() < start.date():
                end = start
        elif end <= start:
            end = start + timedelta(hours=1)
        tz = local_tz_key() or "UTC"
        orig = ini.get("time_zone") or ""
        if not all_day and valid_zone(orig) and orig != tz:
            # Show the wall clock in the event's own zone (Outlook does).
            start, end = local_naive_to_zone(start, orig), local_naive_to_zone(end, orig)
            tz = orig
        return start, end, all_day, tz

    # -- syncing ----------------------------------------------------------------
    def _sync_all_day(self) -> None:
        timed = not self._all_day.get_active()
        self._start_time.set_visible(timed)
        self._end_time.set_visible(timed)
        self._tz_row.set_visible(timed)

    def _sync_repeat(self) -> None:
        if not self._repeat_rows:
            return
        repeating = self._current_freq() != "none"
        ends = self._ends.get_selected()
        self._interval.set_visible(repeating)
        self._ends.set_visible(repeating)
        self._until_row.set_visible(repeating and ends == 1)
        self._count.set_visible(repeating and ends == 2)
        self._repeat.set_subtitle(esc(describe_recurrence(self._current_recurrence()))
                                  if repeating else "")

    def _current_freq(self) -> str:
        idx = self._repeat.get_selected()
        return self._freqs[idx] if 0 <= idx < len(self._freqs) else "none"

    def _current_recurrence(self) -> dict | None:
        return make_recurrence(
            self._current_freq(), self._start_date.get_date(),
            interval=int(self._interval.get_value()),
            end=("never", "date", "count")[min(2, self._ends.get_selected())],
            until=self._until.get_date(), count=int(self._count.get_value()))

    def _read_start(self) -> datetime | None:
        day = self._start_date.get_date()
        if self._all_day.get_active():
            return datetime.combine(day, datetime.min.time())
        text = self._start_time.get_text().strip()
        if not re.fullmatch(r"\d{1,2}:\d{2}", text):
            return None
        h, m = parse_hhmm(text, (-1, -1))
        if h < 0:
            return None
        return datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m)

    def _read_end(self) -> datetime | None:
        day = self._end_date.get_date()
        if self._all_day.get_active():
            return datetime.combine(day, datetime.min.time())
        text = self._end_time.get_text().strip()
        if not re.fullmatch(r"\d{1,2}:\d{2}", text):
            return None
        h, m = parse_hhmm(text, (-1, -1))
        if h < 0:
            return None
        return datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m)

    def _on_start_changed(self, *_a) -> None:
        """Keep the duration when the start moves (Outlook/Teams behaviour)."""
        start = self._read_start()
        if start is None or getattr(self, "_syncing_end", False):
            return
        self._sync_repeat()
        if self._all_day.get_active():
            if self._end_date.get_date() < start.date():
                self._end_date.set_date(start.date())
            return
        end = start + self._duration
        self._syncing_end = True
        self._end_date.set_date(end.date())
        self._end_time.set_text(end.strftime("%H:%M"))
        self._syncing_end = False

    def _on_end_changed(self) -> None:
        if getattr(self, "_syncing_end", False):
            return
        start, end = self._read_start(), self._read_end()
        if start is not None and end is not None and end > start:
            self._duration = end - start

    # -- attendees --------------------------------------------------------------
    def _rebuild_attendee_rows(self) -> None:
        for row in self._att_rows:
            self._att_group.remove(row)
        self._att_rows = []
        for att in self._attendees:
            email, name = att["email"], att.get("name", "")
            row = Adw.ActionRow(title=esc(name or email),
                                subtitle=esc(email) if name and name != email else "")
            optional = Gtk.ToggleButton(label=_("Optional"), valign=Gtk.Align.CENTER,
                                        active=att.get("type") == "optional",
                                        tooltip_text=_("Optional attendee"))
            optional.add_css_class("flat")
            optional.connect("toggled", lambda b, a=att: a.update(
                type="optional" if b.get_active() else "required"))
            if att.get("type") == "resource":
                optional.set_sensitive(False)
            row.add_suffix(optional)
            remove = Gtk.Button(icon_name="list-remove-symbolic",
                                tooltip_text=_("Remove attendee"),
                                valign=Gtk.Align.CENTER)
            remove.add_css_class("flat")
            remove.connect("clicked", lambda _b, e=email: self._remove_attendee(e))
            row.add_suffix(remove)
            self._att_group.add(row)
            self._att_rows.append(row)

    def _remove_attendee(self, email: str) -> None:
        self._attendees = [a for a in self._attendees if a["email"] != email]
        self._rebuild_attendee_rows()

    def attendee_list(self) -> list[dict]:
        """Existing rows + the typed required/optional additions, deduped."""
        out = [{"email": a["email"], "type": a.get("type") or "required"}
               for a in self._attendees]
        seen = {a["email"].lower() for a in out}
        for entry, typ in ((self._add_required, "required"),
                           (self._add_optional, "optional")):
            for email in split_addresses(entry.get_text()):
                if email.lower() not in seen:
                    seen.add(email.lower())
                    out.append({"email": email, "type": typ})
        return out

    # -- availability (Graph getSchedule) ----------------------------------------
    def _check_availability(self) -> None:
        if self._avail_box is None or self._schedule_fn is None:
            return
        emails = [a["email"] for a in self.attendee_list()]
        if self._self_email and "@" in self._self_email:
            emails = [self._self_email] + [e for e in emails
                                           if e.lower() != self._self_email.lower()]
        self._clear_avail()
        if not emails:
            self._avail_box.append(_dim_label(_("Add attendees first.")))
            return
        day = self._start_date.get_date()
        start = f"{day.isoformat()}T{_AVAIL_START_H:02d}:00:00"
        end = f"{day.isoformat()}T{_AVAIL_END_H:02d}:00:00"
        self._avail_box.append(_dim_label(_("Checking availability…")))
        fn = self._schedule_fn
        run_async(lambda: fn(emails, start, end, _AVAIL_STEP),
                  lambda res, err: self._on_availability(emails, res, err))

    def _clear_avail(self) -> None:
        self._avail_areas = []
        child = self._avail_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._avail_box.remove(child)
            child = nxt

    def _on_availability(self, emails, result, error) -> bool:
        self._clear_avail()
        if error:
            self._avail_box.append(_dim_label(
                _("Couldn't check availability: %s") % friendly_error(error)))
            return False
        result = result or {}
        views = []
        for email in emails:
            info = result.get(email.lower()) or {}
            view = info.get("view", "")
            if view:
                views.append(view)
            self._avail_box.append(self._avail_row(email, view, info.get("error", "")))
        legend = _dim_label(_("Blue = busy · light = tentative/elsewhere · "
                              "purple = away · outlined = this event"))
        self._avail_box.append(legend)
        if views:
            btn = Gtk.Button(label=_("Jump to next free slot for everyone"),
                             halign=Gtk.Align.START)
            btn.connect("clicked", lambda _b: self._next_free(views))
            self._avail_box.append(btn)
        return False

    def _avail_row(self, email: str, view: str, error: str) -> Gtk.Widget:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name = Gtk.Label(label=email, xalign=0, width_chars=22, max_width_chars=22,
                         ellipsize=Pango.EllipsizeMode.END)
        name.add_css_class("caption")
        row.append(name)
        if error or not view:
            row.append(_dim_label(error or _("No free/busy information")))
            return row
        area = Gtk.DrawingArea(hexpand=True, content_height=16)
        area.set_draw_func(self._draw_avail, view)
        self._avail_areas.append(area)
        area.set_tooltip_text(_("%(from)02d:00 – %(to)02d:00")
                              % {"from": _AVAIL_START_H, "to": _AVAIL_END_H})
        row.append(area)
        return row

    def _draw_avail(self, area, cr, width, height, view) -> None:
        slots = (_AVAIL_END_H - _AVAIL_START_H) * 60 // _AVAIL_STEP
        cell = width / max(1, slots)
        fg = area.get_color()
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.08)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        for i, ch in enumerate(view[:slots]):
            rgb = _AVAIL_COLORS.get(ch)
            if rgb is None:
                continue
            cr.set_source_rgba(*rgb, 0.9 if ch == "2" else 0.6)
            cr.rectangle(i * cell, 0, max(1.0, cell - 1), height)
            cr.fill()
        # Outline the slot this event currently occupies.
        start, end = self._read_start(), self._read_end()
        if start is not None and end is not None and not self._all_day.get_active():
            base = start.replace(hour=_AVAIL_START_H, minute=0)
            x0 = (start - base).total_seconds() / 60 / _AVAIL_STEP * cell
            x1 = (end - base).total_seconds() / 60 / _AVAIL_STEP * cell
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.9)
            cr.set_line_width(2)
            cr.rectangle(max(0, x0) + 1, 1, max(2, min(width, x1) - max(0, x0) - 2),
                         height - 2)
            cr.stroke()

    def _next_free(self, views) -> None:
        start = self._read_start()
        if start is None or self._all_day.get_active():
            return
        need = max(1, -(-int(self._duration.total_seconds() // 60) // _AVAIL_STEP))
        from_idx = max(0, int(((start.hour - _AVAIL_START_H) * 60 + start.minute)
                              // _AVAIL_STEP))
        idx = first_common_free(views, from_idx, need)
        if idx is None:
            self._avail_box.append(_dim_label(
                _("No common free slot later that day.")))
            return
        minutes = _AVAIL_START_H * 60 + idx * _AVAIL_STEP
        self._start_time.set_text(f"{minutes // 60:02d}:{minutes % 60:02d}")
        for area in self._avail_areas:
            area.queue_draw()  # move the "this event" outline

    # -- attachments -------------------------------------------------------------
    def _rebuild_file_rows(self) -> None:
        if self._files_group is None:
            return
        for row in self._file_rows:
            self._files_group.remove(row)
        self._file_rows = []
        for att in self._init.get("attachments") or []:
            if att.get("id") in self._removed_attachments:
                continue
            row = Adw.ActionRow(title=esc(att.get("name") or _("attachment")),
                                subtitle=_format_size(att.get("size") or 0))
            if self._provider == "microsoft" and att.get("id"):
                rm = Gtk.Button(icon_name="list-remove-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text=_("Remove attachment"))
                rm.add_css_class("flat")
                rm.connect("clicked", lambda _b, i=att["id"]: self._remove_existing(i))
                row.add_suffix(rm)
            self._files_group.add(row)
            self._file_rows.append(row)
        for i, f in enumerate(self._new_files):
            row = Adw.ActionRow(title=esc(f["name"]),
                                subtitle=_("%s · new") % _format_size(len(f["data"])))
            rm = Gtk.Button(icon_name="list-remove-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text=_("Remove attachment"))
            rm.add_css_class("flat")
            rm.connect("clicked", lambda _b, idx=i: self._remove_new(idx))
            row.add_suffix(rm)
            self._files_group.add(row)
            self._file_rows.append(row)

    def _remove_existing(self, att_id: str) -> None:
        self._removed_attachments.append(att_id)
        self._rebuild_file_rows()

    def _remove_new(self, idx: int) -> None:
        if 0 <= idx < len(self._new_files):
            del self._new_files[idx]
        self._rebuild_file_rows()

    def _pick_files(self) -> None:
        dialog = Gtk.FileDialog(title=_("Attach files"))
        root = self.get_root()
        dialog.open_multiple(root if isinstance(root, Gtk.Window) else None, None,
                             self._on_files_picked)

    def _on_files_picked(self, dialog, result) -> None:
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return  # cancelled
        gfiles = [files.get_item(i) for i in range(files.get_n_items())]

        def work():
            out = []
            for g in gfiles:
                ok, data, _etag = g.load_contents(None)
                if not ok:
                    continue
                info = g.query_info("standard::content-type", 0, None)
                from gi.repository import Gio

                ctype = Gio.content_type_get_mime_type(info.get_content_type() or "") \
                    or "application/octet-stream"
                out.append({"name": g.get_basename(), "data": bytes(data),
                            "content_type": ctype})
            return out

        run_async(work, self._on_files_loaded)

    def _on_files_loaded(self, files, error) -> bool:
        if not error and files:
            self._new_files.extend(files)
            self._rebuild_file_rows()
        return False

    # -- collect -----------------------------------------------------------------
    def collect(self):
        """The ``create_event``/``update_event`` keyword fields, or an error
        message (str) to show the user."""
        subject = self._subject.get_text().strip()
        if not subject:
            return _("Give the event a title.")
        all_day = self._all_day.get_active()
        start, end = self._read_start(), self._read_end()
        if start is None or end is None:
            return _("Enter times as HH:MM.")
        if all_day:
            if end < start:
                return _("The event ends before it starts.")
            end = end + timedelta(days=1)  # the inclusive last day → exclusive
        elif end <= start:
            return _("The event must end after it starts.")
        idx = self._tz_row.get_selected()
        tz = self._zones[idx] if 0 <= idx < len(self._zones) else ""
        rec = self._recurrence_field(start)
        if isinstance(rec, str):
            return rec

        body_html, _inline = self._body.get_html()
        plain = self._body.get_plain_text().strip()
        body = body_html if plain else ""
        if (self._mode != "create" and not self._body_was_html
                and plain == (self._init.get("body") or "").strip()):
            body = ""  # untouched plain description: leave the server's copy
        body, dropped = _strip_inline_images(body)
        self.dropped_inline_images = dropped

        fields: dict = {
            "subject": subject,
            "start_iso": local_to_utc_iso(start, all_day=all_day, tz=tz),
            "end_iso": local_to_utc_iso(end, all_day=all_day, tz=tz),
            "all_day": all_day,
            "location": self._location.get_text().strip(),
            "body": body, "html": bool(body),
            "attendees": self.attendee_list(),
            "time_zone": tz or None,
            "recurrence": rec,
            "reminder": self._changed_reminder(),
            "show_as": self._changed_show_as(),
            "private": self._changed_private(),
            "categories": self._changed_categories(),
            "color_id": self._changed_color(),
            "attachments": list(self._new_files) or None,
        }
        online = self._online.get_active()
        if self._mode == "create":
            fields["online"] = online
        else:
            already = bool(self._init.get("is_online") or self._init.get("online_url"))
            fields["online"] = True if (online and not already) else None
        if self._cal_row is not None:
            sel = self._cal_row.get_selected()
            if 0 <= sel < len(self._calendars):
                fields["calendar_id"] = self._calendars[sel].get("id") or None
        return fields

    def removed_attachments(self) -> list[str]:
        return list(self._removed_attachments)

    def _recurrence_field(self, start: datetime):
        if not self._repeat_rows:
            return None  # occurrence / custom pattern: never rewritten
        rec = self._current_recurrence()
        if rec and (self._rec_initial or {}).get("extra"):
            # Google EXDATE/RDATE lines (deleted/moved occurrences) survive.
            rec["extra"] = list(self._rec_initial["extra"])
        if rec and rec.get("end") == "date" and rec.get("until") \
                and rec["until"] < start.date().isoformat():
            return _("The repeat must end after the first event.")
        if self._mode == "create":
            return rec
        before = self._rec_initial
        if self._mode == "series":
            moved = self._init_start_day() != start.date()
            if rec != _comparable(before, rec) or moved:
                return rec  # a moved series start must carry its range too
            return None
        return rec  # a single event that now repeats (None stays None)

    def _init_start_day(self) -> date | None:
        dt = self._init.get("start_dt") or parse_naive(self._init.get("start", ""))
        return dt.date() if dt else None

    def _changed_reminder(self):
        idx = self._reminder.get_selected()
        value = self._reminder_values[idx] if 0 <= idx < len(self._reminder_values) \
            else None
        return value if value != self._rem_initial else None

    def _changed_show_as(self):
        idx = self._show_as.get_selected()
        value = self._show_as_values[idx] if 0 <= idx < len(self._show_as_values) \
            else "busy"
        return value if value != self._show_initial else None

    def _changed_private(self):
        value = self._private.get_active()
        return value if value != bool(self._init.get("private")) else None

    def _changed_categories(self):
        if self._categories is None:
            return None
        cats = [c.strip() for c in self._categories.get_text().split(",") if c.strip()]
        return cats if cats != list(self._init.get("categories") or []) else None

    def _changed_color(self):
        if self._color is None:
            return None
        idx = self._color.get_selected()
        cid = self._color_ids[idx] if 0 <= idx < len(self._color_ids) else ""
        return cid if cid and cid != (self._init.get("color_id") or "") else None

    def grab_title(self) -> None:
        self._subject.grab_focus()


def _not_editable(rec: dict | None, start: date) -> bool:
    """A pattern the editor can't round-trip — kept verbatim, never rewritten:
    provider "custom" rules, and weekly rules on other/several weekdays (the
    editor's Weekly repeats on the start's weekday only)."""
    if not rec:
        return False
    if rec.get("freq") == "custom":
        return True
    if rec.get("freq") == "weekly":
        from .event_time import WEEKDAYS

        return list(rec.get("days") or []) not in ([], [WEEKDAYS[start.weekday()]])
    return False


def _comparable(before: dict | None, now: dict | None) -> dict | None:
    """``before`` reduced to the keys the editor round-trips, so an untouched
    series compares equal to its re-collected recurrence."""
    if not before or not now:
        return before
    keys = set(now)
    return {k: before.get(k, now.get(k)) for k in keys}


def _dim_label(text: str) -> Gtk.Label:
    label = Gtk.Label(label=text, xalign=0, wrap=True)
    label.add_css_class("dim-label")
    label.add_css_class("caption")
    return label


def _format_size(size: int) -> str:
    if not size:
        return ""
    if size < 1024:
        return ngettext("%d byte", "%d bytes", size) % size
    if size < 1024 * 1024:
        return _("%d KB") % (size // 1024)
    return _("%.1f MB") % (size / 1024 / 1024)


class EventWindow(EditorWindow):
    """The new-event window. ``create_fn(**fields)`` runs off-thread and
    receives :meth:`EventForm.collect`'s fields (``create_event`` kwargs)."""

    def __init__(self, window, *, on_calendar: str, create_fn,
                 title: str | None = None, initial: dict | None = None,
                 primary_label: str | None = None, provider: str | None = None,
                 calendars: list | None = None, schedule_fn=None,
                 self_email: str = ""):
        super().__init__(window, title=title or _("New Event"),
                         primary_label=primary_label or _("Create"))
        self._window = window
        self._create_fn = create_fn
        self.form = EventForm(provider=provider, initial=initial, mode="create",
                              calendars=calendars, on_calendar=on_calendar,
                              schedule_fn=schedule_fn, self_email=self_email)
        self.set_body(Gtk.ScrolledWindow(
            vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=self.form))
        self.form.grab_title()

    def on_primary(self) -> None:
        fields = self.form.collect()
        if isinstance(fields, str):
            self.toast(fields)
            return
        if getattr(self.form, "dropped_inline_images", False):
            self.toast(_("Inline images can't go into an event description — "
                         "attach them instead."))
        self.primary_btn.set_sensitive(False)
        self.toast(_("Creating event…"))
        create_fn = self._create_fn
        # Every widget was read in collect(), on the GTK thread — the lambda
        # below is the worker and GTK isn't thread-safe.
        run_async(lambda: create_fn(**fields), self._on_created)

    def _on_created(self, _result, error) -> bool:
        if error:
            self.primary_btn.set_sensitive(True)
            self.toast(_("Couldn't create event: %s") % friendly_error(error))
            return False
        self._window.add_toast(_("Event created."))
        self.close()
        return False
