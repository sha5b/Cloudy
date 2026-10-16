# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""The calendar grid (used by the Calendar tab and the Dashboard).

``MonthGrid`` renders one month as a 7×6 grid of day cells with event chips —
and, with ``modes=True`` (the Calendar tab), also Outlook/Teams-style **Day /
Work week / Week** time grids (:class:`TimeGrid`: hours down the side,
overlapping events side by side, an all-day strip, a red "now" line).

Navigation moves by month / week / day; the title is a date picker. The grid
always reports (and the caller always fetches) the visible **month** grid —
any week or day of the focused date's month lies inside it — so
``on_range(first, last)`` only fires when the focused month changes.

Callbacks: ``on_event(event)`` when an event is clicked (whatever dict was
passed in is handed back verbatim); ``on_create(start, end)`` (naive local
datetimes) on a double-click / drag over empty time; ``on_move(event, start,
end, all_day)`` when an event is dragged to a new time/day or resized —
offered only for events :func:`event_time.can_reschedule` allows;
``on_mode(mode)`` when the user switches view. Events are the normalized dicts
the REST clients return (``start`` ISO, ``subject``, ``all_day``, optional
``color``, ``response``, ``show_as``, ``cancelled``).
"""

from __future__ import annotations

import calendar as _calmod
import re
from datetime import date, datetime, timedelta
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from ..core.gi_compat import require as _gi_require
from .event_time import (
    MIN_SLOT,
    assign_lanes,
    can_reschedule,
    day_segments,
    is_long,
    parse_naive,
    reschedule,
)
from .format import esc
from .metrics import EDGE, SPACE_S, SPACE_XS

PangoCairo = None
if _gi_require("PangoCairo", ("1.0",)) is not None:
    try:
        from gi.repository import PangoCairo  # noqa: F811 - optional namespace
    except ImportError:  # pragma: no cover - degrade: blocks without labels
        PangoCairo = None

_WEEKDAYS = (_("Mon"), _("Tue"), _("Wed"), _("Thu"), _("Fri"), _("Sat"), _("Sun"))
_MAX_CHIPS = 3  # per day cell before "+N more"
MODES = ("day", "workweek", "week", "month")
_MODE_LABELS = {"day": _("Day"), "workweek": _("Work week"), "week": _("Week"),
                "month": _("Month")}
HOUR_PX = 48      # time-grid pixels per hour
_GUTTER = 56      # hour-label column width
_ALLDAY_ROWS = 3  # all-day strip rows before "+N"


def expand_days(ev: dict, window_first: str, window_last: str) -> list[str]:
    """The ISO days an event covers (its day span), clipped to the visible
    window so a year-long event can't fan out hundreds of entries.

    The end date is used as-is (the inclusive last day both providers'
    normalization produces), with one convention exception: an end at exactly
    midnight (``…T00:00:00`` — Graph all-day events, iCal-style exclusive, or
    a timed event running to midnight) covers nothing of that day, so it steps
    back one day."""
    start = (ev.get("start", "") or "")[:10]
    if len(start) < 10:
        return []
    try:
        first = date.fromisoformat(start)
    except ValueError:
        return [start]
    raw_end = ev.get("end", "") or ""
    try:
        last = date.fromisoformat(raw_end[:10]) if len(raw_end) >= 10 else first
    except ValueError:
        last = first
    if last > first and raw_end.partition("T")[2][:8] == "00:00:00":
        # Graph's exclusive midnight END convention for all-day events — and
        # equally any TIMED event ending at midnight (a 23:00–00:00 slot) ends
        # on the previous day; it must not grow a chip on the next one.
        last -= timedelta(days=1)
    try:
        lo = max(first, date.fromisoformat(window_first))
        hi = min(last, date.fromisoformat(window_last))
    except ValueError:
        return [start]
    days: list[str] = []
    day = lo
    while day <= hi:
        days.append(day.isoformat())
        day += timedelta(days=1)
    return days


def days_for(mode: str, anchor: date) -> list[date]:
    """The columns a time-grid mode shows around ``anchor``."""
    if mode == "day":
        return [anchor]
    monday = anchor - timedelta(days=anchor.weekday())
    count = 5 if mode == "workweek" else 7
    return [monday + timedelta(days=i) for i in range(count)]


def shift_anchor(mode: str, anchor: date, delta: int) -> date:
    """Previous/next for a mode: a day, a week, or a month (clamping the day
    of month — 31 Jan + 1 month = 28/29 Feb)."""
    if mode == "day":
        return anchor + timedelta(days=delta)
    if mode in ("week", "workweek"):
        return anchor + timedelta(days=7 * delta)
    m = anchor.month - 1 + delta
    year, month = anchor.year + m // 12, m % 12 + 1
    last = _calmod.monthrange(year, month)[1]
    return date(year, month, min(anchor.day, last))


# -- per-calendar colours --------------------------------------------------
_COLOR_RULES: dict[str, str] = {}
_color_provider = None


def color_class(hex_color: str) -> str:
    """A CSS class tinting a chip with a calendar/event colour ("" when the
    value isn't a ``#rrggbb``). Rules are generated once per colour into one
    APPLICATION-priority provider."""
    global _color_provider
    h = (hex_color or "").strip().lstrip("#").lower()
    if not re.fullmatch(r"[0-9a-f]{6}", h):
        return ""
    cls = f"cloudy-cal-{h}"
    if cls in _COLOR_RULES:
        return cls
    _COLOR_RULES[cls] = (
        f".cloudy-chip.{cls} {{ border-left: 3px solid #{h}; }}\n"
        f".cloudy-chip.allday.{cls} {{ background-color: alpha(#{h}, 0.28); }}\n"
        f".cloudy-cal-dot.{cls} {{ background-color: #{h}; }}")
    display = Gdk.Display.get_default()
    if display is None:
        return cls
    if _color_provider is None:
        _color_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            display, _color_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _color_provider.load_from_string("\n".join(_COLOR_RULES.values()))
    return cls


def _rgba(hex_color: str, fallback: Gdk.RGBA) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    if hex_color and rgba.parse(hex_color):
        return rgba
    return fallback


def _chip_text(ev: dict) -> str:
    start = ev.get("start", "")
    when = "" if ev.get("all_day") or is_long(ev) else start.partition("T")[2][:5]
    subject = ev.get("subject") or _("(no title)")
    if ev.get("cancelled"):
        subject = _("Canceled: %s") % subject
    return f"{when} {subject}".strip()


def _event_tooltip(ev: dict) -> str:
    start, end = ev.get("start", ""), ev.get("end", "")
    if ev.get("all_day"):
        when = _("All day")
    else:
        when = f"{start.partition('T')[2][:5]}–{end.partition('T')[2][:5]}"
    lines = [f"{when}  {ev.get('subject') or _('(no title)')}"]
    if ev.get("location"):
        lines.append(ev["location"])
    if ev.get("calendar"):
        lines.append(ev["calendar"])
    return "\n".join(lines)


class MonthGrid(Gtk.Box):
    __gtype_name__ = "CloudyMonthGrid"

    def __init__(self, on_event=None, on_range=None, *, on_create=None,
                 on_move=None, on_mode=None, modes: bool = False,
                 mode: str = "month"):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._on_event = on_event
        self._on_range = on_range
        self._on_create = on_create
        self._on_move = on_move
        self._on_mode = on_mode
        self._modes = modes
        self._mode = mode if (modes and mode in MODES) else "month"
        self._events: list[dict] = []
        self._anchor = date.today()

        # Header: ‹ Today › [date picker] … [Day|Work week|Week|Month]
        # An Adw.WrapBox so the view switcher drops onto its own line when the
        # pane is narrow (collapsed calendar at phone width) instead of
        # forcing a ~700 px minimum; the date title ellipsizes.
        header = Adw.WrapBox(child_spacing=SPACE_S, line_spacing=SPACE_XS,
                             justify=Adw.JustifyMode.SPREAD,
                             justify_last_line=True,
                             margin_top=SPACE_S, margin_bottom=SPACE_S,
                             margin_start=EDGE, margin_end=EDGE)
        self._prev = Gtk.Button(icon_name="go-previous-symbolic")
        self._prev.add_css_class("flat")
        self._prev.connect("clicked", lambda *_a: self._shift(-1))
        self._next = Gtk.Button(icon_name="go-next-symbolic")
        self._next.add_css_class("flat")
        self._next.connect("clicked", lambda *_a: self._shift(1))
        self._title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self._title.add_css_class("title-3")
        self._picker = Gtk.Calendar()
        self._picker.connect("day-selected", self._on_picked)
        self._picker_pop = Gtk.Popover(child=self._picker)
        title_btn = Gtk.MenuButton(child=self._title, popover=self._picker_pop,
                                   tooltip_text=_("Go to date"))
        title_btn.add_css_class("flat")
        today_btn = Gtk.Button(label=_("Today"))
        today_btn.add_css_class("flat")
        today_btn.connect("clicked", lambda *_a: self._goto_today())
        nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=SPACE_XS)
        nav.append(self._prev)
        nav.append(today_btn)
        nav.append(self._next)
        nav.append(title_btn)
        header.append(nav)
        self._mode_group = None
        if modes:
            group = Adw.ToggleGroup()
            for m in MODES:
                group.add(Adw.Toggle(name=m, label=_MODE_LABELS[m]))
            group.set_active_name(self._mode)
            group.connect("notify::active-name", self._on_mode_toggled)
            self._mode_group = group
            header.append(group)
        self.append(header)

        # Month page: weekday labels + the 7×6 grid.
        month_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._weekrow = Gtk.Grid(column_homogeneous=True,
                                 margin_start=EDGE, margin_end=EDGE)
        for col, name in enumerate(_WEEKDAYS):
            lbl = Gtk.Label(label=name, xalign=0)
            lbl.add_css_class("cloudy-meta")
            self._weekrow.attach(lbl, col, 0, 1, 1)
        month_page.append(self._weekrow)

        self._grid = Gtk.Grid(column_homogeneous=True, row_homogeneous=True,
                              column_spacing=SPACE_XS, row_spacing=SPACE_XS,
                              margin_start=EDGE, margin_end=EDGE, margin_bottom=EDGE)
        self._grid.set_vexpand(True)
        self._grid.set_hexpand(True)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      vexpand=True, child=self._grid)
        month_page.append(scroller)

        self._stack = Gtk.Stack(vexpand=True,
                                transition_type=Gtk.StackTransitionType.CROSSFADE)
        self._stack.add_named(month_page, "month")
        self._time = None
        if modes:
            self._time = TimeGrid(on_event=on_event, on_create=on_create,
                                  on_move=on_move, on_day=self._open_day)
            self._stack.add_named(self._time, "time")
        self.append(self._stack)

        self._rebuild()

    # -- compatibility (the Dashboard / callers read these) ---------------
    @property
    def _year(self) -> int:
        return self._anchor.year

    @property
    def _month(self) -> int:
        return self._anchor.month

    # -- public API -------------------------------------------------------
    def set_events(self, events: list[dict]) -> None:
        self._events = events or []
        self._rebuild()

    def visible_range(self) -> tuple[str, str]:
        """ISO (date-only) first/last day of the focused month's grid — the
        span the caller fetches (it contains every week/day of that month)."""
        weeks = _calmod.Calendar(firstweekday=0).monthdatescalendar(self._year, self._month)
        first, last = weeks[0][0], weeks[-1][-1]
        return first.isoformat(), last.isoformat()

    def displayed_month(self) -> str:
        """``YYYY-MM`` of the month the grid is showing. NOT the same as
        ``visible_range()[0][:7]`` — the grid's first cell usually belongs to
        the previous month."""
        return f"{self._year:04d}-{self._month:02d}"

    def get_mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if not self._modes or mode not in MODES or mode == self._mode:
            return
        self._mode = mode
        group = self._mode_group
        if group is not None and group.get_active_name() != mode:
            group.set_active_name(mode)  # re-enters via _on_mode_toggled (no-op)
        self._rebuild()
        if self._on_mode is not None:
            self._on_mode(mode)

    def get_date(self) -> date:
        return self._anchor

    def set_date(self, day: date) -> None:
        """Focus ``day`` (refetching when the month changes)."""
        old = (self._anchor.year, self._anchor.month)
        self._anchor = day
        self._rebuild()
        if (day.year, day.month) != old:
            self._emit_range()

    # -- navigation -------------------------------------------------------
    def _shift(self, delta: int) -> None:
        self.set_date(shift_anchor(self._mode, self._anchor, delta))

    def _goto_today(self) -> None:
        today = date.today()
        if today == self._anchor:
            if self._time is not None and self._mode != "month":
                self._time.scroll_to_now()
            return
        self.set_date(today)
        if self._time is not None and self._mode != "month":
            self._time.scroll_to_now()

    def _on_picked(self, cal) -> None:
        if getattr(self, "_syncing_picker", False):
            return
        g = cal.get_date()
        self._picker_pop.popdown()
        self.set_date(date(g.get_year(), g.get_month(), g.get_day_of_month()))

    def _on_mode_toggled(self, group, _pspec) -> None:
        mode = group.get_active_name()
        if mode and mode != self._mode:
            self.set_mode(mode)

    def _open_day(self, day: date) -> None:
        """Day number / "+N more" / a time-grid column header → that day."""
        if not self._modes:
            return
        self.set_date(day)
        self.set_mode("day")

    def _emit_range(self) -> None:
        if self._on_range is not None:
            first, last = self.visible_range()
            self._on_range(first, last)

    # -- rendering --------------------------------------------------------
    def _title_text(self) -> str:
        a = self._anchor
        if self._mode == "day":
            return a.strftime("%A, %-d %B %Y")
        if self._mode in ("week", "workweek"):
            days = days_for(self._mode, a)
            first, last = days[0], days[-1]
            if first.month == last.month:
                return f"{first.day} – {last.strftime('%-d %B %Y')}"
            if first.year == last.year:
                return f"{first.strftime('%-d %b')} – {last.strftime('%-d %b %Y')}"
            return f"{first.strftime('%-d %b %Y')} – {last.strftime('%-d %b %Y')}"
        return a.strftime("%B %Y")

    def _rebuild(self) -> None:
        self._title.set_text(self._title_text())
        prev_tip, next_tip = {
            "day": (_("Previous day"), _("Next day")),
            "week": (_("Previous week"), _("Next week")),
            "workweek": (_("Previous week"), _("Next week")),
            "month": (_("Previous month"), _("Next month")),
        }[self._mode]
        self._prev.set_tooltip_text(prev_tip)
        self._next.set_tooltip_text(next_tip)
        self._syncing_picker = True
        self._picker.select_day(GLib.DateTime.new_local(
            self._anchor.year, self._anchor.month, self._anchor.day, 12, 0, 0))
        self._syncing_picker = False
        if self._mode == "month" or self._time is None:
            self._stack.set_visible_child_name("month")
            self._rebuild_month()
        else:
            self._stack.set_visible_child_name("time")
            self._time.set_days(days_for(self._mode, self._anchor), self._events)

    def _rebuild_month(self) -> None:
        child = self._grid.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._grid.remove(child)
            child = nxt

        by_day: dict[str, list[dict]] = {}
        weeks = _calmod.Calendar(firstweekday=0).monthdatescalendar(self._year, self._month)
        for ev in self._events:
            for day in expand_days(ev, weeks[0][0].isoformat(), weeks[-1][-1].isoformat()):
                by_day.setdefault(day, []).append(ev)
        for evs in by_day.values():
            # All-day/long events first (Outlook stacks them on top), then by time.
            evs.sort(key=lambda e: (not is_long(e), e.get("start", "")))

        today = date.today()
        for r, week in enumerate(weeks):
            for c, day in enumerate(week):
                self._grid.attach(
                    self._day_cell(day, day.month == self._month, day == today,
                                   by_day.get(day.isoformat(), [])),
                    c, r, 1, 1)

    def _day_cell(self, day: date, in_month: bool, is_today: bool,
                  events: list[dict]) -> Gtk.Widget:
        cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_XS)
        cell.add_css_class("card")
        cell.add_css_class("cloudy-day")
        if not in_month:
            cell.add_css_class("outside")
        if is_today:
            cell.add_css_class("today")
        num = Gtk.Label(label=str(day.day), xalign=0)
        num.add_css_class("caption")
        if is_today:
            num.add_css_class("accent")
            num.add_css_class("heading")
        if self._modes:
            # The day number opens that day in the Day view.
            num_btn = Gtk.Button(child=num, halign=Gtk.Align.START,
                                 tooltip_text=_("Open this day"))
            num_btn.add_css_class("flat")
            num_btn.add_css_class("cloudy-daynum")
            num_btn.connect("clicked", lambda *_a, d=day: self._open_day(d))
            cell.append(num_btn)
        else:
            num.set_margin_top(SPACE_XS // 2)
            num.set_margin_start(SPACE_S)
            cell.append(num)

        for ev in events[:_MAX_CHIPS]:
            cell.append(self._chip(ev, day))
        if len(events) > _MAX_CHIPS:
            more_text = ngettext("+%d more", "+%d more", len(events) - _MAX_CHIPS) % (
                len(events) - _MAX_CHIPS)
            if self._modes:
                more = Gtk.Button(label=more_text, halign=Gtk.Align.START)
                more.add_css_class("flat")
                more.add_css_class("cloudy-more")
                more.connect("clicked", lambda *_a, d=day: self._open_day(d))
            else:
                more = Gtk.Label(label=more_text, xalign=0, margin_start=SPACE_S)
                more.add_css_class("cloudy-meta")
            cell.append(more)

        if self._on_create is not None:
            # Double-click an empty spot of the day → New event that day.
            click = Gtk.GestureClick()
            click.connect("pressed", self._on_cell_pressed, day)
            cell.add_controller(click)
        if self._on_move is not None:
            drop = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
            drop.connect("drop", self._on_chip_dropped, day)
            cell.add_controller(drop)
        return cell

    def _on_cell_pressed(self, _gesture, n_press, _x, _y, day: date) -> None:
        if n_press == 2 and self._on_create is not None:
            start = datetime.combine(day, datetime.min.time()).replace(hour=9)
            self._on_create(start, start + timedelta(minutes=30))

    def _chip(self, ev: dict, day: date | None = None) -> Gtk.Widget:
        btn = Gtk.Button(has_frame=False)
        btn.add_css_class("flat")
        btn.add_css_class("cloudy-chip")
        if is_long(ev):
            btn.add_css_class("allday")
        cls = color_class(ev.get("color", ""))
        if cls:
            btn.add_css_class(cls)
        resp = (ev.get("response") or "").lower()
        if resp in ("notresponded", "needsaction") or ev.get("show_as") == "tentative":
            btn.add_css_class("dim-label")  # unanswered/tentative reads as provisional
        if ev.get("show_as") == "free":
            btn.add_css_class("free")
        lbl = Gtk.Label(label=esc(_chip_text(ev)), xalign=0, use_markup=True,
                        ellipsize=Pango.EllipsizeMode.END)
        lbl.add_css_class("caption")
        if resp == "declined" or ev.get("cancelled"):
            lbl.add_css_class("cloudy-strikethrough")
        btn.set_child(lbl)
        btn.set_tooltip_text(_event_tooltip(ev))
        if self._on_event is not None:
            btn.connect("clicked", lambda *_a, e=ev: self._on_event(e))
        if self._on_move is not None and day is not None and can_reschedule(ev):
            source = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
            source.connect("prepare", self._on_chip_prepare, ev, day)
            btn.add_controller(source)
        return btn

    def _on_chip_prepare(self, _source, _x, _y, ev: dict, day: date):
        self._dragging = (ev, day)
        return Gdk.ContentProvider.new_for_value(str(ev.get("id") or ""))

    def _on_chip_dropped(self, _target, value, _x, _y, day: date) -> bool:
        dragging = getattr(self, "_dragging", None)
        self._dragging = None
        if not dragging or self._on_move is None:
            return False
        ev, from_day = dragging
        if str(ev.get("id") or "") != str(value) or day == from_day:
            return False
        moved = reschedule(ev, days=(day - from_day).days)
        if moved is None:
            return False
        self._on_move(ev, *moved)
        return True


class TimeGrid(Gtk.Box):
    """Day / week time grid: a header row of dates, an all-day strip, and a
    scrollable 24-hour canvas where timed events are drawn as blocks laid out
    in overlap lanes. Drawn with cairo on one ``Gtk.DrawingArea`` (hit-tested
    for clicks, tooltips and drags)."""

    __gtype_name__ = "CloudyTimeGrid"

    def __init__(self, *, on_event=None, on_create=None, on_move=None, on_day=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._on_event = on_event
        self._on_create = on_create
        self._on_move = on_move
        self._on_day = on_day
        self._days: list[date] = []
        self._events: list[dict] = []
        self._hits: list[tuple] = []     # (x, y, w, h, ev, day_index)
        self._drag: dict | None = None
        self._last_click = (0, -1.0, -1.0)  # (monotonic µs, x, y) for double-click
        self._scrolled_once = False
        self._scroll_wait = 0  # vadjustment "changed" handler awaiting a size
        self._now_tick = None

        self._head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                             margin_start=EDGE, margin_end=EDGE)
        self.append(self._head)
        self._allday = Gtk.Grid(column_homogeneous=True, row_spacing=2)
        allday_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                             margin_start=EDGE, margin_end=EDGE, margin_bottom=SPACE_XS)
        gutter_lbl = Gtk.Label(label=_("All day"), width_request=_GUTTER, xalign=0,
                               valign=Gtk.Align.START)
        gutter_lbl.add_css_class("cloudy-meta")
        allday_row.append(gutter_lbl)
        self._allday.set_hexpand(True)
        allday_row.append(self._allday)
        self.append(allday_row)
        self.append(Gtk.Separator())

        self._hours = Gtk.DrawingArea(content_width=_GUTTER,
                                      content_height=24 * HOUR_PX)
        self._hours.set_draw_func(self._draw_hours)
        self._canvas = Gtk.DrawingArea(content_height=24 * HOUR_PX, hexpand=True,
                                       has_tooltip=True)
        self._canvas.add_css_class("cloudy-timegrid")
        self._canvas.set_draw_func(self._draw)
        self._canvas.connect("query-tooltip", self._on_tooltip)
        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self._canvas.add_controller(drag)
        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                       margin_start=EDGE, margin_end=EDGE)
        body.append(self._hours)
        body.append(self._canvas)
        self._scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                            vexpand=True, child=body)
        self.append(self._scroller)
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    # -- public -----------------------------------------------------------
    def set_days(self, days: list[date], events: list[dict]) -> None:
        self._days = list(days)
        self._events = list(events or [])
        self._drag = None
        self._rebuild_header()
        self._rebuild_allday()
        self._canvas.queue_draw()
        if not self._scrolled_once:
            GLib.idle_add(self._initial_scroll)

    def scroll_to_now(self) -> None:
        now = datetime.now()
        self._scroll_to_minute(max(0, now.hour * 60 + now.minute - 90))

    # -- lifecycle --------------------------------------------------------
    def _on_map(self, *_a) -> None:
        if self._now_tick is None:
            # Move the "now" line along while visible.
            self._now_tick = GLib.timeout_add_seconds(60, self._tick)

    def _on_unmap(self, *_a) -> None:
        if self._now_tick is not None:
            GLib.source_remove(self._now_tick)
            self._now_tick = None

    def _tick(self) -> bool:
        self._canvas.queue_draw()
        return True

    def _initial_scroll(self, *_a) -> bool:
        adj = self._scroller.get_vadjustment()
        if adj.get_upper() <= 1:
            # Not allocated yet (e.g. hidden behind the agenda in a collapsed
            # split). Wait for the adjustment to get its range instead of
            # re-queuing an idle forever (a busy loop while unmapped).
            if not self._scroll_wait:
                self._scroll_wait = adj.connect("changed", self._on_adj_ready)
            return False
        self._scrolled_once = True
        if date.today() in self._days:
            self.scroll_to_now()
        else:
            self._scroll_to_minute(7 * 60)
        return False

    def _on_adj_ready(self, adj) -> None:
        if adj.get_upper() <= 1:
            return
        adj.disconnect(self._scroll_wait)
        self._scroll_wait = 0
        if not self._scrolled_once:
            GLib.idle_add(self._initial_scroll)

    def _scroll_to_minute(self, minute: int) -> None:
        self._scroller.get_vadjustment().set_value(minute * HOUR_PX / 60)

    # -- header + all-day strip ---------------------------------------------
    def _rebuild_header(self) -> None:
        _clear(self._head)
        self._head.append(Gtk.Box(width_request=_GUTTER))
        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, homogeneous=True,
                       hexpand=True)
        today = date.today()
        for day in self._days:
            # Two short lines ("Mon" over "12") so seven columns still fit a
            # phone-width pane; ellipsizes rather than widening the grid.
            label = Gtk.Label(label=day.strftime("%a\n%-d"), xalign=0,
                              ellipsize=Pango.EllipsizeMode.END)
            label.add_css_class("heading" if day == today else "cloudy-meta")
            if day == today:
                label.add_css_class("accent")
            btn = Gtk.Button(child=label, tooltip_text=day.strftime("%A, %-d %B %Y"))
            btn.add_css_class("flat")
            btn.add_css_class("cloudy-daynum")
            btn.add_css_class("cloudy-timehead")
            if self._on_day is not None and len(self._days) > 1:
                btn.connect("clicked", lambda *_a, d=day: self._on_day(d))
            cols.append(btn)
        self._head.append(cols)

    def _rebuild_allday(self) -> None:
        _clear(self._allday)
        n = len(self._days)
        if not n:
            return
        first, last = self._days[0].isoformat(), self._days[-1].isoformat()
        rows: list[list[bool]] = []
        placed = 0
        hidden_per_col = [0] * n
        longs = [ev for ev in self._events if is_long(ev)]
        longs.sort(key=lambda e: (e.get("start", ""), e.get("subject", "")))
        for ev in longs:
            span = expand_days(ev, first, last)
            if not span:
                continue
            c0 = (date.fromisoformat(span[0]) - self._days[0]).days
            c1 = (date.fromisoformat(span[-1]) - self._days[0]).days
            c0, c1 = max(0, c0), min(n - 1, c1)
            row = next((i for i, r in enumerate(rows)
                        if not any(r[c0:c1 + 1])), None)
            if row is None:
                rows.append([False] * n)
                row = len(rows) - 1
            if row >= _ALLDAY_ROWS:
                for c in range(c0, c1 + 1):
                    hidden_per_col[c] += 1
                continue
            for c in range(c0, c1 + 1):
                rows[row][c] = True
            chip = _time_chip(ev, self._on_event)
            self._allday.attach(chip, c0, row, c1 - c0 + 1, 1)
            placed += 1
        for c, hidden in enumerate(hidden_per_col):
            if hidden:
                more = Gtk.Button(label=ngettext("+%d more", "+%d more", hidden) % hidden,
                                  halign=Gtk.Align.START)
                more.add_css_class("flat")
                more.add_css_class("cloudy-more")
                if self._on_day is not None:
                    more.connect("clicked", lambda *_a, d=self._days[c]: self._on_day(d))
                self._allday.attach(more, c, _ALLDAY_ROWS, 1, 1)
        if not placed and not any(hidden_per_col):
            # Keep the strip's columns (and height) stable when it's empty.
            for c in range(n):
                self._allday.attach(Gtk.Box(height_request=4), c, 0, 1, 1)

    # -- drawing ------------------------------------------------------------
    def _draw_hours(self, area, cr, _width, _height) -> None:
        fg = area.get_color()
        for hour in range(1, 24):
            y = hour * HOUR_PX
            text = f"{hour:02d}:00"
            if PangoCairo is not None:
                layout = area.create_pango_layout(text)
                layout.set_font_description(_font(area, 0.8))
                _w, h = layout.get_pixel_size()
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.6)
                cr.move_to(4, y - h / 2)
                PangoCairo.show_layout(cr, layout)

    def _col_width(self, width: float) -> float:
        return width / max(1, len(self._days))

    def _draw(self, area, cr, width, height) -> None:
        fg = area.get_color()
        accent = _accent_rgba()
        n = len(self._days)
        colw = self._col_width(width)
        today = date.today()
        cr.set_line_width(1)

        # Today column tint.
        for i, day in enumerate(self._days):
            if day == today:
                cr.set_source_rgba(accent.red, accent.green, accent.blue, 0.07)
                cr.rectangle(i * colw, 0, colw, height)
                cr.fill()
        # Hour / half-hour lines and column separators.
        for hour in range(24):
            y = hour * HOUR_PX + 0.5
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.12)
            cr.move_to(0, y)
            cr.line_to(width, y)
            cr.stroke()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.05)
            cr.move_to(0, y + HOUR_PX / 2)
            cr.line_to(width, y + HOUR_PX / 2)
            cr.stroke()
        cr.set_line_width(1)
        for i in range(n + 1):
            x = round(i * colw) + 0.5
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.12)
            cr.move_to(x, 0)
            cr.line_to(x, height)
            cr.stroke()

        # Events.
        self._hits = []
        drag = self._drag if (self._drag and self._drag.get("active")) else None
        dragged_id = drag["ev"].get("id") if drag and drag.get("ev") is not None else None
        for i, day in enumerate(self._days):
            for ev, s, e, lane, lanes in assign_lanes(day_segments(self._events, day)):
                lane_w = colw / max(1, lanes)
                x = i * colw + lane * lane_w + 2
                w = max(8.0, lane_w - 4)
                y = s * HOUR_PX / 60 + 1
                h = max(MIN_SLOT * HOUR_PX / 60, (e - s) * HOUR_PX / 60) - 2
                ghost = dragged_id is not None and ev.get("id") == dragged_id \
                    and drag["kind"] in ("move", "resize")
                self._draw_block(area, cr, ev, x, y, w, h, fg, accent,
                                 alpha_scale=0.35 if ghost else 1.0)
                self._hits.append((x, y, w, h, ev, i))

        # Drag previews: the moved/resized block, or the new-event selection.
        if drag is not None:
            self._draw_drag_preview(area, cr, drag, colw, fg, accent)

        # Now line.
        if today in self._days:
            now = datetime.now()
            i = self._days.index(today)
            y = (now.hour * 60 + now.minute) * HOUR_PX / 60
            cr.set_source_rgba(0.88, 0.11, 0.14, 0.95)
            cr.set_line_width(2)
            cr.move_to(i * colw, y)
            cr.line_to((i + 1) * colw, y)
            cr.stroke()
            cr.arc(i * colw + 3, y, 4, 0, 6.2832)
            cr.fill()

    def _draw_block(self, area, cr, ev, x, y, w, h, fg, accent, *,
                    alpha_scale: float = 1.0) -> None:
        color = _rgba(ev.get("color", ""), accent)
        resp = (ev.get("response") or "").lower()
        pending = resp in ("notresponded", "needsaction")
        declined = resp == "declined" or ev.get("cancelled")
        show_as = ev.get("show_as") or ""
        solid = not (pending or declined or show_as in ("free", "tentative"))
        fill_a = (0.85 if solid else 0.22) * alpha_scale
        _rounded(cr, x, y, w, h, 4)
        cr.set_source_rgba(color.red, color.green, color.blue, fill_a)
        cr.fill_preserve()
        cr.set_source_rgba(color.red, color.green, color.blue, 0.9 * alpha_scale)
        cr.set_line_width(1)
        cr.stroke()
        # Left accent bar on light blocks so the calendar colour still reads.
        if not solid:
            cr.rectangle(x, y, 3, h)
            cr.fill()
        if PangoCairo is None or h < 10 or w < 14:
            return
        text_rgb = (1, 1, 1) if solid else (fg.red, fg.green, fg.blue)
        subject = ev.get("subject") or _("(no title)")
        if ev.get("cancelled"):
            subject = _("Canceled: %s") % subject
        start, end = ev.get("start", ""), ev.get("end", "")
        when = f"{start.partition('T')[2][:5]}–{end.partition('T')[2][:5]}"
        markup = f"<b>{GLib.markup_escape_text(subject)}</b>"
        if declined:
            markup = f"<s>{markup}</s>"
        if h >= 30:
            markup += f"\n{GLib.markup_escape_text(when)}"
            if ev.get("location") and h >= 44:
                markup += f" · {GLib.markup_escape_text(ev['location'])}"
        layout = area.create_pango_layout("")
        layout.set_font_description(_font(area, 0.8))
        layout.set_markup(markup, -1)
        layout.set_width(int(max(1, w - 8) * Pango.SCALE))
        layout.set_height(int(max(1, h - 4) * Pango.SCALE))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        cr.save()
        _rounded(cr, x, y, w, h, 4)
        cr.clip()
        cr.set_source_rgba(*text_rgb, alpha_scale)
        cr.move_to(x + 5, y + 2)
        PangoCairo.show_layout(cr, layout)
        cr.restore()

    def _draw_drag_preview(self, area, cr, drag, colw, fg, accent) -> None:
        if drag["kind"] == "create":
            s, e, col = self._create_range(drag)
            x, y = col * colw + 2, s * HOUR_PX / 60
            _rounded(cr, x, y, colw - 4, max(4, (e - s) * HOUR_PX / 60), 4)
            cr.set_source_rgba(accent.red, accent.green, accent.blue, 0.35)
            cr.fill_preserve()
            cr.set_source_rgba(accent.red, accent.green, accent.blue, 0.9)
            cr.stroke()
            return
        moved = self._drag_result(drag)
        if moved is None:
            return
        new_start, new_end, _all_day = moved
        preview = dict(drag["ev"])
        preview["start"] = new_start.strftime("%Y-%m-%dT%H:%M:%S")
        preview["end"] = new_end.strftime("%Y-%m-%dT%H:%M:%S")
        for i, day in enumerate(self._days):
            for ev, s, e in day_segments([preview], day):
                y = s * HOUR_PX / 60 + 1
                h = max(MIN_SLOT * HOUR_PX / 60, (e - s) * HOUR_PX / 60) - 2
                self._draw_block(area, cr, ev, i * colw + 2, y, colw - 4, h, fg, accent)

    # -- hit testing / interaction --------------------------------------------
    def _hit(self, x: float, y: float):
        for hx, hy, hw, hh, ev, col in reversed(self._hits):
            if hx <= x <= hx + hw and hy <= y <= hy + hh:
                return ev, col, (hy + hh) - y
        return None

    def _point(self, x: float, y: float) -> tuple[int, int]:
        """(column, minute snapped to MIN_SLOT) under a canvas point."""
        width = self._canvas.get_width() or 1
        col = int(x // self._col_width(width))
        col = min(max(col, 0), max(0, len(self._days) - 1))
        minute = int(round((y * 60 / HOUR_PX) / MIN_SLOT) * MIN_SLOT)
        return col, min(max(minute, 0), 24 * 60)

    def _on_tooltip(self, _area, x, y, _keyboard, tooltip) -> bool:
        hit = self._hit(x, y)
        if hit is None:
            return False
        tooltip.set_text(_event_tooltip(hit[0]))
        return True

    def _on_drag_begin(self, _gesture, x, y) -> None:
        hit = self._hit(x, y)
        drag = {"x": x, "y": y, "dx": 0.0, "dy": 0.0, "active": False}
        if hit is not None:
            ev, col, from_bottom = hit
            movable = self._on_move is not None and can_reschedule(ev)
            kind = "click"
            if movable:
                kind = "resize" if from_bottom <= 6 else "move"
            drag.update(ev=ev, col=col, kind=kind)
        else:
            drag.update(ev=None, col=self._point(x, y)[0],
                        kind="create" if self._on_create is not None else "none")
        self._drag = drag

    def _on_drag_update(self, _gesture, dx, dy) -> None:
        drag = self._drag
        if drag is None:
            return
        drag["dx"], drag["dy"] = dx, dy
        if not drag["active"] and (abs(dx) > 4 or abs(dy) > 4) \
                and drag["kind"] in ("move", "resize", "create"):
            drag["active"] = True
        if drag["active"]:
            self._canvas.queue_draw()

    def _on_drag_end(self, _gesture, dx, dy) -> None:
        drag, self._drag = self._drag, None
        if drag is None:
            return
        drag["dx"], drag["dy"] = dx, dy
        if not drag["active"]:
            self._canvas.queue_draw()
            self._click(drag)
            return
        self._canvas.queue_draw()
        if drag["kind"] == "create" and self._on_create is not None:
            s, e, col = self._create_range(drag)
            base = datetime.combine(self._days[col], datetime.min.time())
            self._on_create(base + timedelta(minutes=s), base + timedelta(minutes=e))
            return
        moved = self._drag_result(drag)
        if moved is not None and self._on_move is not None:
            orig = (parse_naive(drag["ev"].get("start", "")),
                    parse_naive(drag["ev"].get("end", "")))
            if (moved[0], moved[1]) != orig:
                self._on_move(drag["ev"], *moved)

    def _click(self, drag: dict) -> None:
        ev = drag.get("ev")
        if ev is not None:
            if self._on_event is not None:
                self._on_event(ev)
            return
        if self._on_create is None or not self._days:
            return
        now = GLib.get_monotonic_time()
        last_t, last_x, last_y = self._last_click
        settings = Gtk.Settings.get_default()
        dbl = (settings.get_property("gtk-double-click-time") if settings else 400) * 1000
        if now - last_t <= dbl and abs(drag["x"] - last_x) < 8 \
                and abs(drag["y"] - last_y) < 8:
            self._last_click = (0, -1.0, -1.0)
            col, _m = self._point(drag["x"], drag["y"])
            # The half-hour slot under the pointer (Outlook's double-click).
            minute = int(drag["y"] * 60 / HOUR_PX) // 30 * 30
            base = datetime.combine(self._days[col], datetime.min.time())
            start = base + timedelta(minutes=min(max(0, minute), 24 * 60 - 30))
            self._on_create(start, start + timedelta(minutes=30))
        else:
            self._last_click = (now, drag["x"], drag["y"])

    def _create_range(self, drag: dict) -> tuple[int, int, int]:
        """(start_min, end_min, column) of a drag over empty time."""
        col, m0 = self._point(drag["x"], drag["y"])
        _c, m1 = self._point(drag["x"], drag["y"] + drag["dy"])
        lo, hi = min(m0, m1), max(m0, m1)
        if hi - lo < MIN_SLOT:
            hi = min(24 * 60, lo + MIN_SLOT * 2)
        return lo, hi, col

    def _drag_result(self, drag: dict):
        ev = drag.get("ev")
        if ev is None:
            return None
        minutes = int(round((drag["dy"] * 60 / HOUR_PX) / MIN_SLOT) * MIN_SLOT)
        if drag["kind"] == "resize":
            return reschedule(ev, end_minutes=minutes)
        if drag["kind"] != "move":
            return None
        width = self._canvas.get_width() or 1
        colw = self._col_width(width)
        new_col = int((drag["x"] + drag["dx"]) // colw)
        new_col = min(max(new_col, 0), len(self._days) - 1)
        return reschedule(ev, days=new_col - drag["col"], minutes=minutes)


def _time_chip(ev: dict, on_event) -> Gtk.Widget:
    btn = Gtk.Button(has_frame=False, margin_start=1, margin_end=1)
    btn.add_css_class("flat")
    btn.add_css_class("cloudy-chip")
    btn.add_css_class("allday")
    cls = color_class(ev.get("color", ""))
    if cls:
        btn.add_css_class(cls)
    resp = (ev.get("response") or "").lower()
    if resp in ("notresponded", "needsaction"):
        btn.add_css_class("dim-label")
    lbl = Gtk.Label(label=esc(_chip_text(ev)), xalign=0, use_markup=True,
                    ellipsize=Pango.EllipsizeMode.END)
    lbl.add_css_class("caption")
    if resp == "declined" or ev.get("cancelled"):
        lbl.add_css_class("cloudy-strikethrough")
    btn.set_child(lbl)
    btn.set_tooltip_text(_event_tooltip(ev))
    if on_event is not None:
        btn.connect("clicked", lambda *_a, e=ev: on_event(e))
    return btn


def _clear(container) -> None:
    child = container.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        container.remove(child)
        child = nxt


def _rounded(cr, x, y, w, h, r) -> None:
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -1.5708, 0)
    cr.arc(x + w - r, y + h - r, r, 0, 1.5708)
    cr.arc(x + r, y + h - r, r, 1.5708, 3.1416)
    cr.arc(x + r, y + r, r, 3.1416, 4.7124)
    cr.close_path()


def _accent_rgba() -> Gdk.RGBA:
    """The app's brand accent (style.css overrides libadwaita's accent with
    it, so the system accent colour is deliberately not used here)."""
    rgba = Gdk.RGBA()
    rgba.parse("#2190a4")
    return rgba


def _font(widget, scale: float) -> Pango.FontDescription:
    desc = widget.get_pango_context().get_font_description().copy()
    size = desc.get_size() or 10 * Pango.SCALE
    desc.set_size(int(size * scale))
    return desc
