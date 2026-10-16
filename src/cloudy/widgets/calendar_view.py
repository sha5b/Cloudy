# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Calendar surface: Day / Work week / Week / Month views with an agenda list
alongside.

Left pane = the source switcher (Microsoft: Me / Teams / Shared), a search
entry (typing filters the month; Enter searches the whole calendar on the
server) and an agenda list of the focused month's events. Right pane = the
calendar grid (``widgets/month_grid.MonthGrid`` with its time-grid modes), a
"Calendars" menu to show/hide and identify (color) each calendar of the Me
source, and drag-to-reschedule / double-click-or-drag-to-create. Clicking an
event — in the agenda or the grid — opens it in a standalone, non-modal
**event window** (``widgets/event_window.EventDetailWindow``).

The chosen view mode and the hidden calendars are remembered per account in
``$XDG_CONFIG_HOME/cloudy/calendar-view.json`` (a GSettings key would need a
schema rebuild; this is per-account UI state).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from .event_time import local_to_utc_iso
from .event_window import EventDetailWindow
from .format import parse_iso_utc
from .month_grid import MonthGrid, color_class, expand_days
from .source_nav import (
    SCOPE_HINT,
    SourceTabs,
    action_row,
    clear_listbox,
    data_rows,
    ellipsize_dropdown,
    friendly_error,
    invalidate_cached,
    is_pinned,
    is_scope_error,
    message_row,
    move_selection,
    present_add_shared_dialog,
    run_async,
    toggle_pin,
)


# Agenda response markers, keyed by the raw provider responseStatus (lowercased).
# (icon, css accent class, tooltip). "notresponded"/"needsaction" stay unmarked
# here — those rows are instead dimmed wholesale (see _event_row).
_RESP_ICONS = {
    "accepted": ("object-select-symbolic", "success", _("Accepted")),
    "tentativelyaccepted": ("dialog-question-symbolic", "warning", _("Tentative")),
    "tentative": ("dialog-question-symbolic", "warning", _("Tentative")),
    "declined": ("window-close-symbolic", "error", _("Declined")),
}


class CalendarView(Adw.Bin):
    __gtype_name__ = "CloudyCalendarView"

    def __init__(self, window, account):
        super().__init__()
        self._window = window
        self._account = account
        # Me / Teams / Shared sources are work/school-only; personal Microsoft
        # accounts (and Google) get just their own calendar.
        self._is_ms = account.provider == "microsoft" and not account.is_personal
        self._source = "me"
        self._context = None        # group id (teams) or address (shared)
        self._groups = None         # lazily loaded list[{id, name}]
        self._ctx_items: list = []
        self._suppress = False
        self._events: list = []
        self._has_data = False
        self._query = ""  # agenda search filter
        self._no_matches_row = None  # transient "No events match …" placeholder
        # Live "happening now" tracking: a per-minute tick (only while the view is
        # on screen) re-marks events as they start/end and periodically refetches,
        # so "Live now" appears without a manual reload.
        self._live_ids: set = set()
        self._tick_id = None
        self._tick_count = 0
        self._calendars: list = []  # the Me source's calendars (lazy)
        prefs = _load_prefs().get(account.id, {})
        self._hidden: set = set(prefs.get("hidden") or [])
        self._search_results = None  # list while showing server search hits
        self._search_query = ""

        # -- right pane: calendar grid (built first; the loader feeds it) ----
        self._grid = MonthGrid(
            on_event=self._open_event, on_range=self._on_grid_range,
            on_create=self._create_at, on_move=self._move_event,
            on_mode=self._on_mode_changed, modes=True,
            mode=prefs.get("mode") or "month")

        # -- left pane: source switcher + agenda list --------------------
        self._ctx_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        self._ctx_dd.add_css_class("flat")
        self._ctx_dd.set_hexpand(True)
        ellipsize_dropdown(self._ctx_dd, _("Choose a calendar"))
        self._ctx_dd.connect("notify::selected", self._on_ctx_changed)
        self._add_shared_btn = Gtk.Button(
            icon_name="list-add-symbolic", tooltip_text=_("Add a shared mailbox"))
        self._add_shared_btn.add_css_class("flat")
        self._add_shared_btn.connect("clicked", self._on_add_shared)
        self._star_btn = Gtk.Button(
            icon_name="non-starred-symbolic",
            tooltip_text=_("Pin this calendar to the Dashboard"))
        self._star_btn.add_css_class("flat")
        self._star_btn.connect("clicked", self._on_star_clicked)
        self._ctx_current = None  # {"id", "name"} of the selected team/shared source

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.MULTIPLE,
                                 valign=Gtk.Align.START)
        self._list.add_css_class("navigation-sidebar")
        self._list.connect("row-activated", self._on_row_activated)
        self._list.set_filter_func(self._filter_row)
        # ←/→ and ↑/↓ move between events; Shift extends; Delete removes the
        # selection; Enter opens. (Arrows only move — opening spawns a window.)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_list_key)
        self._list.add_controller(keys)
        list_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         vexpand=True)
        list_scroll.set_child(self._list)

        self._search = Gtk.SearchEntry(
            placeholder_text=_("Search events…"), hexpand=True,
            tooltip_text=_("Type to filter this month · Enter searches all events"))
        self._search.connect("search-changed", self._on_search_changed)
        self._search.connect("activate", self._on_search_activate)

        new_btn = Gtk.Button(
            icon_name="appointment-new-symbolic", tooltip_text=_("New event"))
        new_btn.connect("clicked", self._on_new_event_clicked)
        meet_btn = Gtk.Button(
            icon_name="camera-web-symbolic",
            tooltip_text=_("Meet now — start an instant online meeting"))
        meet_btn.connect("clicked", self._on_meet_now_clicked)

        show_grid_btn = Gtk.Button(
            icon_name="x-office-calendar-symbolic", tooltip_text=_("Show Calendar"),
            visible=False)
        show_grid_btn.update_property([Gtk.AccessibleProperty.LABEL], [_("Show Calendar")])
        show_grid_btn.connect("clicked", lambda *_a: self._split.set_show_content(True))

        sidebar_tb = Adw.ToolbarView()
        if self._is_ms:
            header = Adw.HeaderBar(
                show_start_title_buttons=False, show_end_title_buttons=False,
                show_back_button=False,
                title_widget=SourceTabs(self._on_source_changed))
            header.pack_start(new_btn)
            header.pack_start(meet_btn)
            header.pack_end(show_grid_btn)
            sidebar_tb.add_top_bar(header)
            bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                          margin_top=6, margin_bottom=6, margin_start=10, margin_end=10)
            range_lbl = Gtk.Label(label=_("Agenda"), xalign=0, hexpand=True)
            range_lbl.add_css_class("dim-label")
            bar.append(range_lbl)
            bar.append(self._ctx_dd)
            bar.append(self._star_btn)
            bar.append(self._add_shared_btn)
            sidebar_tb.add_top_bar(bar)
        else:
            # No title widget: the header shows the NavigationPage title
            # ("Agenda"), styled as a proper (bold) header title.
            header = Adw.HeaderBar(
                show_start_title_buttons=False, show_end_title_buttons=False,
                show_back_button=False)
            header.pack_start(new_btn)
            header.pack_start(meet_btn)
            header.pack_end(show_grid_btn)
            sidebar_tb.add_top_bar(header)
        search_bar = Gtk.Box(margin_top=6, margin_bottom=6,
                            margin_start=10, margin_end=10)
        search_bar.append(self._search)
        sidebar_tb.add_top_bar(search_bar)
        sidebar_tb.set_content(list_scroll)
        sidebar_page = Adw.NavigationPage(title=_("Agenda"), tag="agenda")
        sidebar_page.set_child(sidebar_tb)

        content_header = Adw.HeaderBar(show_start_title_buttons=False,
                                       show_end_title_buttons=False)
        # Show/hide + color legend for the Me source's calendars.
        self._cal_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                                margin_top=6, margin_bottom=6, margin_start=6,
                                margin_end=6)
        self._cal_btn = Gtk.MenuButton(
            icon_name="x-office-calendar-symbolic", tooltip_text=_("Calendars"),
            popover=Gtk.Popover(child=self._cal_box), visible=False)
        content_header.pack_end(self._cal_btn)
        content_tb = Adw.ToolbarView()
        content_tb.add_top_bar(content_header)
        content_tb.set_content(self._grid)
        content_page = Adw.NavigationPage(title=_("Calendar"), tag="month")
        content_page.set_child(content_tb)

        self._split = Adw.NavigationSplitView(
            min_sidebar_width=300, max_sidebar_width=420, sidebar_width_fraction=0.32,
        )
        self._split.set_sidebar(sidebar_page)
        self._split.set_content(content_page)
        self.set_child(self._split)
        # Collapsed (narrow) the split shows only the agenda; this header button
        # is the way to the month/week grid, and only exists while collapsed.
        self._split.bind_property("collapsed", show_grid_btn, "visible",
                                  GObject.BindingFlags.SYNC_CREATE)

        self._update_source_ui()
        self._select_context(None)  # load "Me" from cache or the server
        self._load_calendars()

        # Only tick while the calendar is actually shown — no wasted timers (or
        # background refetches) for an account/tab the user isn't looking at.
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    # -- live tick (happening-now markers + periodic refetch) ------------
    def _on_map(self, *_a) -> None:
        if self._tick_id is None:
            self._tick_id = GLib.timeout_add_seconds(60, self._tick)
        self._tick()  # re-mark immediately on (re)appear

    def _on_unmap(self, *_a) -> None:
        if self._tick_id is not None:
            GLib.source_remove(self._tick_id)
            self._tick_id = None

    def _tick(self) -> bool:
        # Re-mark live events if the "happening now" set changed (an event just
        # started or ended); a cheap recompute avoids re-rendering every minute.
        live = {ev.get("id") for ev in self._events if _is_live(ev)}
        if live != self._live_ids:
            self._render(self._events)
        # Every 5 minutes, refetch so server-side additions/changes show up live.
        # Keep _has_data as-is: a transient fetch error then leaves the stale
        # (still-shown) data on screen instead of blanking the agenda.
        self._tick_count += 1
        if self._tick_count % 5 == 0:
            self._load_async()
        return True  # keep the timer alive (removed on unmap)

    def refresh_live(self) -> None:
        """Refetch the active source/month. Called by the notifier when its poll
        spots a new upcoming event, so the calendar updates without a reload."""
        self._has_data = False
        self._load_async()

    # -- range (the grid's visible month drives what we fetch) -----------
    def _range_iso(self) -> tuple[str, str]:
        first, last = self._grid.visible_range()
        # Pad one day on each side: the window is UTC-truncated at day
        # boundaries, so an event whose UTC instant falls just outside it (any
        # non-UTC local offset) was missed even though its local day is on the
        # grid. The grid/agenda key by date, so an extra day of data is
        # harmless (it simply renders nothing outside the grid's own days).
        pad_first = datetime.strptime(first, "%Y-%m-%d").date() - timedelta(days=1)
        pad_last = datetime.strptime(last, "%Y-%m-%d").date() + timedelta(days=1)
        return f"{pad_first}T00:00:00Z", f"{pad_last}T23:59:59Z"

    def _on_grid_range(self, _first: str, _last: str) -> None:
        # The grid moved to another month — refetch that span.
        self._has_data = False
        self._load_async()

    # -- cache + agenda list ---------------------------------------------
    def _cache_key(self) -> str:
        # The DISPLAYED month, not visible_range()[0][:7]: the grid's first
        # cell usually falls in the previous month, and that mislabeled key
        # made the EDS publisher write July's events into a "June" bucket
        # that then fought the background publisher's real June bucket.
        month = self._grid.displayed_month()
        if self._source == "teams" and self._context:
            return f"{self._account.id}:events:group:{self._context}:{month}"
        if self._source == "shared" and self._context:
            return f"{self._account.id}:events:shared:{self._context}:{month}"
        return f"{self._account.id}:events:me:{month}"

    def _clear(self) -> None:
        clear_listbox(self._list)
        self._no_matches_row = None  # cleared along with the list

    def _set_message(self, text: str) -> None:
        self._clear()
        self._forget_events()
        self._list.append(message_row(text))

    def _forget_events(self) -> None:
        """Drop the rendered events along with the agenda: the minute tick
        re-renders ``self._events`` when the live set changes, which otherwise
        replaced a loading/error/re-auth message with the PREVIOUS source's
        events."""
        self._events = []
        self._live_ids = set()

    def _render(self, events) -> None:
        self._events = events
        self._live_ids = {ev.get("id") for ev in events if _is_live(ev)}
        shown = self._visible(events)
        self._grid.set_events(shown)
        if self._search_results is not None:
            return  # the agenda shows search hits until the search is cleared
        self._clear()
        if not shown:
            self._list.append(message_row(
                _("No events this month.") if not events
                else _("All events this month are on hidden calendars.")))
            self._has_data = bool(events)
            return
        events = shown
        # Group by day SPAN (not just the start date): an event covering
        # several days appears under each day it covers, matching the grid.
        first, last = self._grid.visible_range()
        by_day: dict[str, list] = {}
        for ev in events:
            for day in expand_days(ev, first, last):
                by_day.setdefault(day, []).append(ev)
        for day in sorted(by_day):
            evs = by_day[day]
            evs.sort(key=lambda e: (e.get("start", ""), e.get("subject", "")))
            self._list.append(self._day_header(day))
            for ev in evs:
                self._list.append(self._event_row(ev))
        self._has_data = True
        # A re-render (refresh / live tick) under an active search must keep
        # the "No events match" placeholder in step with the new rows.
        self._sync_no_matches()

    def _day_header(self, day: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        row._day = day  # type: ignore[attr-defined] - tagged for header pruning
        label = Gtk.Label(label=_pretty_day(day), xalign=0,
                          margin_top=10, margin_bottom=2, margin_start=12)
        label.add_css_class("heading")
        label.add_css_class("dim-label")
        row.set_child(label)
        return row

    def _event_row(self, ev) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=True)
        row._ev = ev  # type: ignore[attr-defined]
        row._search = " ".join(
            [ev.get("subject", "") or "", ev.get("location", "") or "",
             ev.get("calendar", "") or ""] + list(ev.get("categories") or [])).lower()
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12,
                      margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        row.set_child(box)

        cls = color_class(ev.get("color", ""))
        dot = Gtk.Box(width_request=4, valign=Gtk.Align.FILL)
        dot.add_css_class("cloudy-cal-dot")
        dot.add_css_class("bar")
        if cls:
            dot.add_css_class(cls)
        box.append(dot)
        time_lbl = Gtk.Label(label=_time_label(ev), xalign=0, width_chars=11)
        time_lbl.add_css_class("caption")
        time_lbl.add_css_class("dim-label")
        time_lbl.set_valign(Gtk.Align.START)
        box.append(time_lbl)

        # An invite you haven't answered shows up but reads as provisional:
        # dimmed text + a "needs reply" dot. It stays activatable so a click
        # opens the detail window where you can Accept/Tentative/Decline.
        resp = (ev.get("response") or "").lower()
        pending = resp in ("notresponded", "needsaction")
        if pending:
            row.add_css_class("dim-label")
        icon = _RESP_ICONS.get(resp)
        if icon:
            dot = Gtk.Image.new_from_icon_name(icon[0])
            dot.set_pixel_size(12)
            dot.add_css_class(icon[1])
            dot.set_valign(Gtk.Align.START)
            dot.set_margin_top(2)
            dot.set_tooltip_text(icon[2])
            box.append(dot)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        box.append(text)
        if _is_live(ev):
            live = Gtk.Label(label=_("● Live now"), xalign=0)
            live.add_css_class("cloudy-live")
            text.append(live)
        subject = ev.get("subject") or _("(no title)")
        if ev.get("cancelled"):
            subject = _("Canceled: %s") % subject
        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        title = Gtk.Label(label=subject, xalign=0, hexpand=True,
                          ellipsize=Pango.EllipsizeMode.END)
        title.add_css_class("body")
        if resp == "declined" or ev.get("cancelled"):
            title.add_css_class("cloudy-strikethrough")
        title_row.append(title)
        for flag, icon_name, tip in (
                (ev.get("recurring"), "view-refresh-symbolic", _("Recurring")),
                (ev.get("private"), "changes-prevent-symbolic", _("Private")),
                (ev.get("online_url"), "camera-web-symbolic", _("Online meeting"))):
            if flag:
                img = Gtk.Image.new_from_icon_name(icon_name)
                img.set_pixel_size(12)
                img.add_css_class("dim-label")
                img.set_tooltip_text(tip)
                title_row.append(img)
        text.append(title_row)
        # Location and, when both exist, the owning calendar's name (Google
        # merges several calendars into one agenda — show which one each event
        # came from without losing the room).
        location = ev.get("location") or ""
        calendar_name = ev.get("calendar") or ""
        subtitle = (f"{location} · {calendar_name}" if location and calendar_name
                    else (location or calendar_name))
        if subtitle:
            sub = Gtk.Label(label=subtitle, xalign=0,
                            ellipsize=Pango.EllipsizeMode.END)
            sub.add_css_class("caption")
            sub.add_css_class("dim-label")
            text.append(sub)
        return row

    # -- search (filter the agenda) --------------------------------------
    def _on_search_changed(self, entry) -> None:
        self._query = entry.get_text().strip().lower()
        if self._search_results is not None and \
                entry.get_text().strip() != self._search_query:
            self._end_search()  # editing the query leaves the server results
        self._list.invalidate_filter()
        self._sync_no_matches()

    def _on_search_activate(self, entry) -> None:
        """Enter: search every event on the server (not just this month)."""
        query = entry.get_text().strip()
        if not query:
            return
        if self._is_ms and self._source != "me":
            self._window.add_toast(_("Search covers your own calendar only."))
            return
        self._search_results = []
        self._search_query = query
        self._clear()
        self._list.append(message_row(_("Searching all events…")))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.search_events(query)

        run_async(work, lambda res, err: self._on_search_results(query, res, err))

    def _on_search_results(self, query, results, error) -> bool:
        if self._search_results is None or self._search_query != query:
            return False  # the search was cleared/replaced meanwhile
        self._clear()
        if error:
            self._list.append(message_row(
                _("Couldn't search: %s") % friendly_error(error)))
            return False
        results = list(results or [])
        self._search_results = results
        header = Gtk.ListBoxRow(activatable=False, selectable=False)
        lbl = Gtk.Label(label=ngettext(
            "%(n)d result for “%(q)s” — clear the search to return",
            "%(n)d results for “%(q)s” — clear the search to return",
            len(results)) % {"n": len(results), "q": query},
                        xalign=0, wrap=True, margin_top=10, margin_bottom=4,
                        margin_start=12, margin_end=12)
        lbl.add_css_class("dim-label")
        header.set_child(lbl)
        header._no_match = True  # type: ignore[attr-defined] - filter keeps it
        self._list.append(header)
        results.sort(key=lambda e: e.get("start", ""), reverse=True)
        for ev in results:
            row = self._event_row(ev)
            row._search_hit = True  # type: ignore[attr-defined]
            date_lbl = Gtk.Label(label=_pretty_day((ev.get("start") or "")[:10]),
                                 xalign=0)
            date_lbl.add_css_class("caption")
            date_lbl.add_css_class("dim-label")
            self._list.append(row)
            row.get_child().get_last_child().append(date_lbl)
        return False

    def _end_search(self) -> None:
        if self._search_results is None:
            return
        self._search_results = None
        self._render(self._events)

    def _filter_row(self, row) -> bool:
        if getattr(row, "_search_hit", False):
            return True  # server results aren't re-filtered locally
        if getattr(row, "_no_match", False):
            return True  # the transient placeholder itself stays visible
        if not self._query:
            return True
        text = getattr(row, "_search", None)  # event rows only; hides day headers
        return text is not None and self._query in text

    def _sync_no_matches(self) -> None:
        """Show a transient dimmed row when the search hides everything.

        Carries neither ``_ev`` nor ``_search`` (plus a ``_no_match`` marker so
        the filter keeps it), so arrow-nav and the filter itself skip it."""
        if self._no_matches_row is not None:
            self._list.remove(self._no_matches_row)
            self._no_matches_row = None
        if not self._query or self._search_results is not None:
            return
        for row in data_rows(self._list, "_ev"):
            if self._query in (getattr(row, "_search", "") or ""):
                return  # at least one match — nothing to show
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        label = Gtk.Label(label=_("No events match “%s”") % self._query, xalign=0,
                          margin_top=10, margin_bottom=10, margin_start=12, wrap=True)
        label.add_css_class("dim-label")
        row.set_child(label)
        row._no_match = True  # type: ignore[attr-defined]
        self._list.append(row)
        self._no_matches_row = row

    # -- sources (Me / Teams / Shared) -----------------------------------
    def _shared_addresses(self) -> list:
        return list(self._account.shared_mailboxes or [])

    def _update_source_ui(self) -> None:
        self._cal_btn.set_visible(self._source == "me" and len(self._calendars) > 1)
        if not self._is_ms:
            return
        self._ctx_dd.set_visible(self._source in ("teams", "shared"))
        self._add_shared_btn.set_visible(self._source == "shared")
        if self._source == "me":
            self._ctx_current = None
        self._update_star()

    def _update_star(self) -> None:
        active = self._source in ("teams", "shared") and self._ctx_current is not None
        self._star_btn.set_visible(active)
        if not active:
            return
        pinned = is_pinned(self._account, "calendar", self._source, self._ctx_current["id"])
        self._star_btn.set_icon_name("starred-symbolic" if pinned else "non-starred-symbolic")

    def _on_star_clicked(self, _btn) -> None:
        if self._ctx_current is None:
            return
        toggle_pin(self._window, self._account, kind="calendar", source=self._source,
                   sid=self._ctx_current["id"], name=self._ctx_current["name"])
        self._update_star()

    def _on_source_changed(self, source) -> None:
        if source == self._source:
            return
        self._source = source
        self._update_source_ui()
        if source == "me":
            self._select_context(None)
        else:
            self._populate_context()

    def _populate_context(self) -> None:
        """Fill the context dropdown (teams list or shared-mailbox list)."""
        if self._source == "teams":
            if self._groups is None:  # first visit: fetch the group list
                self._set_message(_("Loading teams…"))
                self._load_groups_async()
                return
            items = [{"id": g["id"], "name": g["name"]} for g in self._groups]
            empty = _("No team calendars.")
        else:  # shared
            items = [{"id": a, "name": a} for a in self._shared_addresses()]
            empty = _("Add a shared mailbox with +.")
        self._ctx_items = items
        self._suppress = True
        self._ctx_dd.set_model(Gtk.StringList.new([i["name"] for i in items] or [_("None")]))
        self._ctx_dd.set_sensitive(bool(items))
        self._ctx_dd.set_selected(0)
        self._suppress = False
        if not items:
            self._ctx_current = None
            self._update_star()
            self._set_message(empty)
            self._grid.set_events([])
            return
        self._ctx_current = items[0]
        self._update_star()
        self._select_context(items[0]["id"])

    def _on_ctx_changed(self, dropdown, _pspec) -> None:
        if self._suppress:
            return
        idx = dropdown.get_selected()
        if 0 <= idx < len(self._ctx_items):
            self._ctx_current = self._ctx_items[idx]
            self._update_star()
            self._select_context(self._ctx_items[idx]["id"])

    def _on_add_shared(self, _btn) -> None:
        present_add_shared_dialog(
            self._window, self._account, lambda _addr: self._populate_context())

    def _load_groups_async(self) -> None:
        from .graph_helper import build_graph_client

        run_async(
            lambda: build_graph_client(
                self._window.get_application(), self._account).list_groups(),
            self._on_groups_loaded,
        )

    def _on_groups_loaded(self, groups, error) -> bool:
        if error is not None:
            self._groups = []
            if self._source != "teams":
                return False  # user moved on — don't paint over that source
            if is_scope_error(error) or "Group.Read" in str(error):
                self._reauth_prompt()
            else:
                self._set_message(_("Couldn't load teams: %s") % friendly_error(error))
            return False
        self._groups = groups
        if self._source == "teams":
            self._populate_context()
        return False

    def _reauth_prompt(self) -> None:
        self._clear()
        self._forget_events()
        self._list.append(action_row(
            SCOPE_HINT, _("Sign In Again"),
            lambda: self._window.sign_in_account(self._account)))

    # -- loading events ---------------------------------------------------
    def _select_context(self, context) -> None:
        """Switch to a calendar source, showing cached events if fresh enough."""
        self._context = context
        self._has_data = False
        cached = self._window.get_application().cache.get(self._cache_key())
        if cached is not None:
            self._render(cached[0])
            if cached[1]:
                return  # fresh; skip the fetch
        else:
            self._set_message(_("Loading calendar…"))
        self._load_async()

    def _load_async(self) -> None:
        start_iso, end_iso = self._range_iso()
        source, context, key = self._source, self._context, self._cache_key()

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            if source == "teams" and context:
                return client.list_group_events(context, start_iso, end_iso)
            if source == "shared" and context:
                return client.list_shared_events(context, start_iso, end_iso)
            return client.list_events(start_iso, end_iso)

        run_async(work, lambda events, error: self._on_loaded(key, events, error))

    def _on_loaded(self, key, events, error) -> bool:
        # Cache successful loads even if the user already switched away.
        if not error and events is not None:
            self._window.get_application().cache.set(key, events)
            # Mirror your own calendar into the GNOME Shell calendar (EDS),
            # best-effort and off-thread (no-op unless the setting is on).
            if key.startswith(f"{self._account.id}:events:me:"):
                month = key.split(":")[-1]
                self._publish_to_eds(events, month)
        if key != self._cache_key():
            return False  # a stale response for a source/month we left
        if error:
            if not self._has_data:
                if is_scope_error(error):
                    self._reauth_prompt()
                else:
                    self._set_message(_("Couldn't load calendar: %s") % friendly_error(error))
            return False
        self._render(events)
        return False

    # -- open / create ----------------------------------------------------
    def _on_row_activated(self, _list, row) -> None:
        ev = getattr(row, "_ev", None)
        if ev is not None and ev.get("id"):
            self._open_event(ev)

    def _open_event(self, ev) -> None:
        self.open_event(ev["id"])

    def open_event(self, event_id) -> None:
        """Open an event in a detail window (also the notification deep-link)."""
        EventDetailWindow(self._window, self._account, event_id,
                          on_changed=self._reload_current).present()

    # -- keyboard navigation / multi-select ------------------------------
    def _event_rows(self) -> list:
        # Only rows the search filter hasn't hidden — arrow keys used to jump
        # to (and focus) invisible rows while a query was active.
        return [r for r in data_rows(self._list, "_ev") if r.get_visible()]

    def _nav(self, delta: int, *, extend: bool = False) -> None:
        move_selection(self._list, self._event_rows(), delta, extend=extend)

    def _on_list_key(self, _ctrl, keyval, _code, state) -> bool:
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval in (Gdk.KEY_Up, Gdk.KEY_Left):
            self._nav(-1, extend=shift)
            return True
        if keyval in (Gdk.KEY_Down, Gdk.KEY_Right):
            self._nav(+1, extend=shift)
            return True
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            self._delete_selected()
            return True
        return False

    def _delete_selected(self) -> None:
        if self._is_ms and self._source == "teams":
            self._window.add_toast(_("Team calendars are read-only here."))
            return
        rows = [r for r in self._list.get_selected_rows()
                if getattr(r, "_ev", None) is not None]
        ids = [r._ev.get("id") for r in rows if r._ev.get("id")]
        if not ids:
            return
        for row in rows:  # optimistic removal
            self._list.remove(row)
        self._prune_empty_headers()
        self._window.add_toast(
            ngettext("Deleted %d event", "Deleted %d events", len(ids)) % len(ids)
            if len(ids) > 1 else _("Event deleted"))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            for ev_id in ids:
                client.delete_event(ev_id)

        run_async(work, lambda _r, error: self._on_deleted(error))

    def _prune_empty_headers(self) -> None:
        """Drop day-header rows left with no event rows under them (the
        optimistic multi-delete removed their last event; the resync rebuilds
        everything anyway, but the interim frame must not show orphan dates)."""
        empty: list = []
        header = None
        has_events = False
        child = self._list.get_first_child()
        while child is not None:
            if getattr(child, "_day", None) is not None:
                if header is not None and not has_events:
                    empty.append(header)
                header, has_events = child, False
            elif getattr(child, "_ev", None) is not None:
                has_events = True
            child = child.get_next_sibling()
        if header is not None and not has_events:
            empty.append(header)
        for row in empty:
            self._list.remove(row)

    def _on_deleted(self, error) -> bool:
        if error:
            self._window.add_toast(_("Couldn't delete: %s") % friendly_error(error))
        self._reload_current()  # resync from the server either way
        return False

    def _create_context(self):
        """Return ``(source, address)`` for the calendar to write to."""
        if self._is_ms and self._source == "shared" and self._ctx_current is not None:
            return "shared", self._ctx_current["id"]
        return "me", None

    def _on_new_event_clicked(self, _btn, initial: dict | None = None) -> None:
        if self._is_ms and self._source == "teams":
            self._window.add_toast(
                _("Team calendars are read-only here. Switch to Me or Shared."))
            return
        source, address = self._create_context()
        on_calendar = address if (source == "shared" and address) \
            else self._account.display_name

        def create(**fields):
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            result = client.create_event(source=source, address=address, **fields)
            GLib.idle_add(self._reload_current)
            return result

        from .event_compose import EventWindow

        schedule_fn = None
        if self._is_ms:
            def schedule_fn(emails, start, end, interval):
                from .clients import build_account_client

                return build_account_client(
                    self._window.get_application(), self._account
                ).get_schedule(emails, start, end, interval)
        calendars = self._calendars if source == "me" else None
        EventWindow(self._window, on_calendar=on_calendar, create_fn=create,
                    initial=initial, provider=self._account.provider,
                    calendars=calendars, schedule_fn=schedule_fn,
                    self_email=self._account.display_name).present()

    def _create_at(self, start, end) -> None:
        """Grid double-click / drag over empty time → New event prefilled."""
        self._on_new_event_clicked(None, initial={"start_dt": start, "end_dt": end})

    def _move_event(self, ev, start, end, all_day) -> None:
        """Drag-to-reschedule from the grid: optimistic move, then PATCH."""
        if not ev.get("id"):
            return
        fmt = "%Y-%m-%d" if (all_day and "T" not in (ev.get("start") or "")) \
            else "%Y-%m-%dT%H:%M:%S"
        moved = dict(ev)
        moved["start"] = start.strftime(fmt)
        end_shown = end
        if all_day and "T" not in (ev.get("end") or ""):
            end_shown = end - timedelta(days=1)  # Google keeps inclusive ends
        moved["end"] = end_shown.strftime(fmt)
        self._render([moved if e is ev else e for e in self._events])
        self._window.add_toast(_("Moving “%s”…") % (ev.get("subject") or _("event")))
        eid, subject = ev["id"], ev.get("subject") or ""
        start_iso = local_to_utc_iso(start, all_day=all_day)
        end_iso = local_to_utc_iso(end, all_day=all_day)

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.update_event(eid, subject=subject, start_iso=start_iso,
                                       end_iso=end_iso, all_day=all_day)

        run_async(work, lambda _r, err: self._on_moved(err))

    def _on_moved(self, error) -> bool:
        if error:
            self._window.add_toast(_("Couldn't move event: %s") % friendly_error(error))
        self._reload_current()  # resync either way (rolls back a failed move)
        return False

    def _on_mode_changed(self, mode: str) -> None:
        self._save_prefs(mode=mode)

    # -- calendars (show/hide + colors) ------------------------------------
    def _load_calendars(self) -> None:
        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_calendars()

        run_async(work, self._on_calendars)

    def _on_calendars(self, calendars, error) -> bool:
        if error or not calendars:
            return False
        if self._account.provider == "google":
            # Only Google's "shown" calendars are aggregated (list_events).
            calendars = [c for c in calendars if c.get("selected") or c.get("primary")]
        self._calendars = calendars
        _clear_box(self._cal_box)
        head = Gtk.Label(label=_("Show calendars"), xalign=0, margin_bottom=4)
        head.add_css_class("heading")
        self._cal_box.append(head)
        for cal in calendars:
            check = Gtk.CheckButton(active=cal.get("id") not in self._hidden)
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            dot = Gtk.Box(width_request=12, height_request=12, valign=Gtk.Align.CENTER)
            dot.add_css_class("cloudy-cal-dot")
            cls = color_class(cal.get("color", ""))
            if cls:
                dot.add_css_class(cls)
            row.append(dot)
            row.append(Gtk.Label(label=cal.get("name") or cal.get("id", ""), xalign=0,
                                 ellipsize=Pango.EllipsizeMode.END,
                                 max_width_chars=32))
            check.set_child(row)
            check.connect("toggled", self._on_calendar_toggled, cal.get("id", ""))
            self._cal_box.append(check)
        self._update_source_ui()
        return False

    def _on_calendar_toggled(self, check, cal_id: str) -> None:
        if check.get_active():
            self._hidden.discard(cal_id)
        else:
            self._hidden.add(cal_id)
        self._save_prefs(hidden=sorted(self._hidden))
        self._render(self._events)

    def _visible(self, events) -> list:
        if self._source != "me" or not self._hidden:
            return list(events)
        return [e for e in events if e.get("calendar_id", "") not in self._hidden]

    def _save_prefs(self, **changes) -> None:
        prefs = _load_prefs()
        entry = prefs.setdefault(self._account.id, {})
        entry.update(changes)
        _store_prefs(prefs)

    def _on_meet_now_clicked(self, _btn) -> None:
        """Create an instant online meeting (now → +30 min) and open its join
        link in the browser. Teams returns the link immediately; Google Meet may
        provision it a moment later, so fall back to opening the event detail
        (where the Join button appears) when the link isn't in the response yet."""
        if self._is_ms and self._source == "teams":
            self._window.add_toast(_("Team calendars are read-only here."))
            return
        source, address = self._create_context()
        now = datetime.now(timezone.utc)
        start_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = (now + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._window.add_toast(_("Starting meeting…"))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.create_event(
                source=source, address=address, subject=_("Meeting"),
                start_iso=start_iso, end_iso=end_iso, online=True)

        run_async(work, self._on_meet_now_created)

    def _on_meet_now_created(self, result, error) -> bool:
        if error or not result:
            self._window.add_toast(_("Couldn't start meeting: %s") % friendly_error(error))
            return False
        self._reload_current()
        url = _join_url(result)
        if url:
            self._window.open_uri(url)
        elif result.get("id"):
            self.open_event(result["id"])  # link provisioning; Join shows there
        return False

    def _reload_current(self) -> bool:
        """Force a re-fetch of the active source/month after a write."""
        # Other months/sources (and the Dashboard) also hold this account's
        # events; drop them all so switching there can't show the pre-write data.
        invalidate_cached(self._window.get_application(), self._account.id, "events")
        self._has_data = False
        self._load_async()
        return False

    def _publish_to_eds(self, events, month: str) -> None:
        import threading

        app = self._window.get_application()
        account = self._account

        def work():
            try:
                from ..core.eds_publish import publish_events

                publish_events(app, account, events, month=month)
            except Exception:  # noqa: BLE001 - EDS mirroring never affects the UI
                pass

        threading.Thread(target=work, daemon=True).start()


def _prefs_path() -> str:
    return os.path.join(GLib.get_user_config_dir(), "cloudy", "calendar-view.json")


def _load_prefs() -> dict:
    try:
        with open(_prefs_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _store_prefs(prefs: dict) -> None:
    path = _prefs_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(prefs, fh)
        os.replace(tmp, path)
    except OSError:
        pass  # UI state only — never worth an error


def _clear_box(box) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _join_url(event: dict) -> str:
    """A meeting join link from a raw create_event response — Graph
    (``onlineMeeting.joinUrl``) or Google (``hangoutLink`` / conference video
    entry point). Empty when the provider hasn't provisioned one yet."""
    url = (event.get("onlineMeeting") or {}).get("joinUrl") or event.get("hangoutLink")
    if not url:
        for ep in (event.get("conferenceData") or {}).get("entryPoints", []):
            if ep.get("entryPointType") == "video" and ep.get("uri"):
                return ep["uri"]
    return url or ""


def _is_live(ev) -> bool:
    """True when the event is happening right now (start ≤ now ≤ end)."""
    if ev.get("all_day"):
        return False
    start = parse_iso_utc(ev.get("start", ""))
    end = parse_iso_utc(ev.get("end", ""))
    if start is None or end is None:
        return False
    return start <= datetime.now(timezone.utc) <= end


def _time_label(ev) -> str:
    start, end = ev.get("start", ""), ev.get("end", "")
    if ev.get("all_day"):
        return _("All day")
    if "T" in start:
        begin = start.partition("T")[2][:5]
        finish = end.partition("T")[2][:5] if "T" in end else ""
        return f"{begin}–{finish}" if finish and end[:10] == start[:10] else begin
    return ""


def _pretty_day(day: str) -> str:
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        return day
    today = datetime.now().date()
    if d == today:
        return _("Today · %s") % day
    if d == today + timedelta(days=1):
        return _("Tomorrow · %s") % day
    return day
