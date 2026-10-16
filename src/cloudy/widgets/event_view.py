# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Reading-pane content for a single calendar event (Outlook-style detail).

Shows the time (and the event's own time zone when it differs), the repeat
pattern, location, organizer, show-as / private / reminder / calendar,
categories, a Join/Open action bar, a cancelled-meeting banner, RSVP (with an
optional message, "don't send", series scope and — Microsoft — "propose a
new time"), attachments, the attendee response tracker and the description
rendered as HTML.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from gettext import gettext as _

from gi.repository import Adw, Gio, Gtk, Pango

from .event_time import (
    describe_recurrence,
    local_tz_key,
    reminder_label,
    show_as_label,
)
from .format import esc, sender_name

_RSVP = (
    ("accept", _("Accept"), "accepted"),
    ("tentativelyAccept", _("Tentative"), "tentativelyAccepted"),
    ("decline", _("Decline"), "declined"),
)

# Canonical response → (icon, label, CSS accent). Covers both Microsoft
# (none/organizer/tentativelyAccepted/accepted/declined/notResponded) and Google
# (needsAction/declined/tentative/accepted) vocabularies via _norm_response.
_RESP_META = {
    "accepted": ("object-select-symbolic", _("Accepted"), "success"),
    "tentative": ("dialog-question-symbolic", _("Tentative"), "warning"),
    "declined": ("window-close-symbolic", _("Declined"), "error"),
    "none": ("mail-unread-symbolic", _("No reply"), "dim-label"),
}
_RESP_ORDER = ("accepted", "tentative", "declined", "none")


def _norm_response(raw: str) -> str:
    r = (raw or "").lower()
    if r == "accepted" or r == "organizer":
        return "accepted"
    if r in ("tentativelyaccepted", "tentative"):
        return "tentative"
    if r == "declined":
        return "declined"
    return "none"  # none / notresponded / needsaction / ""


def _open_uri(uri: str) -> None:
    if not uri:
        return
    # Gtk.show_uri routes through the OpenURI portal under Flatpak, where
    # Gio.AppInfo.launch_default_for_uri finds no handler and silently no-ops —
    # which is why "Join meeting" did nothing in the sandboxed build. Fall back
    # to AppInfo off-sandbox.
    try:
        Gtk.show_uri(None, uri, 0)  # 0 == GDK_CURRENT_TIME
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except Exception:  # noqa: BLE001
        pass


def build_event_content(event: dict, *, on_rsvp=None, on_attachment=None,
                        on_remove=None) -> Gtk.Widget:
    """Build the detail widget.

    ``on_rsvp(action, **opts)`` answers the invite (``opts``: ``comment``,
    ``send``, ``series``, ``proposed`` = ``(start_dt, end_dt)`` naive local);
    ``on_attachment(att)`` opens an attachment; ``on_remove()`` removes a
    cancelled meeting from the calendar."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

    header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                     margin_top=16, margin_bottom=10, margin_start=20, margin_end=20)
    box.append(header)

    cancelled = bool(event.get("cancelled"))
    if cancelled:
        banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lbl = Gtk.Label(label=_("This meeting was canceled by the organizer."),
                        xalign=0, wrap=True, hexpand=True)
        lbl.add_css_class("error")
        lbl.add_css_class("heading")
        banner.append(lbl)
        if on_remove is not None:
            remove = Gtk.Button(label=_("Remove from calendar"),
                                valign=Gtk.Align.CENTER)
            remove.add_css_class("destructive-action")
            remove.connect("clicked", lambda *_a: on_remove())
            banner.append(remove)
        header.append(banner)

    subject = Gtk.Label(label=event.get("subject") or _("(no title)"), xalign=0, wrap=True)
    subject.add_css_class("title-2")
    if cancelled:
        subject.add_css_class("cloudy-strikethrough")
    header.append(subject)

    when = _format_when(event.get("start", ""), event.get("end", ""), event.get("all_day"))
    tz = event.get("time_zone") or ""
    if when and tz and not event.get("all_day") and _foreign_zone(tz):
        when = _("%(when)s (your time) · organized in %(tz)s") % {"when": when, "tz": tz}
    if when:
        header.append(_meta_row("x-office-calendar-symbolic", when))
    repeat = describe_recurrence(event.get("recurrence"))
    if not repeat and event.get("recurring"):
        repeat = _("Part of a recurring series")
    if repeat:
        header.append(_meta_row("view-refresh-symbolic", repeat))
    if event.get("location"):
        header.append(_meta_row("mark-location-symbolic", event["location"]))
    if event.get("organizer"):
        header.append(_meta_row("contact-new-symbolic",
                                _("Organizer: %s") % sender_name(event["organizer"])))
    facts = _facts_line(event)
    if facts:
        header.append(_meta_row("dialog-information-symbolic", facts))
    if event.get("categories"):
        header.append(_categories_row(event["categories"]))
    attendees = event.get("attendees") or []

    # Action bar: Join / Open in calendar / RSVP.
    actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, margin_top=6,
                      hexpand=True)
    if event.get("online_url") and not cancelled:
        join = Gtk.Button(label=_("Join meeting"))
        join.add_css_class("suggested-action")
        join.connect("clicked", lambda *_a: _open_uri(event["online_url"]))
        actions.append(join)
    if event.get("web_link"):
        opn = Gtk.Button(label=_("Open in calendar"))
        opn.connect("clicked", lambda *_a: _open_uri(event["web_link"]))
        actions.append(opn)
    if actions.get_first_child() is not None:
        header.append(actions)

    if event.get("can_respond") and on_rsvp is not None and not cancelled:
        header.append(build_rsvp_bar(
            event.get("response"), on_rsvp, rich=True,
            can_propose=bool(event.get("can_propose"))
            and event.get("provider") == "microsoft",
            series=bool(event.get("series_id"))
            and not event.get("series_master"),
            start=event.get("start", ""), end=event.get("end", ""),
            all_day=bool(event.get("all_day"))))

    if event.get("attachments"):
        header.append(_attachments_section(event["attachments"], on_attachment))

    if attendees:
        header.append(_responses_section(attendees))

    box.append(Gtk.Separator())

    body = event.get("body", "")
    if body and body.strip():
        from .message_view import html_body_widget

        box.append(html_body_widget(body, event.get("body_html", False)))
    else:
        empty = Adw.StatusPage(icon_name="x-office-calendar-symbolic",
                               title=_("No description"))
        empty.set_vexpand(True)
        box.append(empty)
    return box


def _foreign_zone(tz: str) -> bool:
    """True when the event's own zone is a real, different IANA zone (Graph
    may report Windows names / "tzone://Microsoft/Custom" — not shown)."""
    if "/" not in tz or tz.startswith("tzone:"):
        return False
    return tz != (local_tz_key() or "")


def _facts_line(event: dict) -> str:
    """'Busy · Private · Reminder: 15 minutes before · Work calendar'."""
    parts = []
    if event.get("show_as"):
        parts.append(show_as_label(event["show_as"]))
    if event.get("private"):
        parts.append(_("Private"))
    reminder = event.get("reminder")
    if reminder is not None:
        parts.append(_("Reminder: %s") % reminder_label(reminder).lower()
                     if reminder >= 0 else _("No reminder"))
    if event.get("calendar"):
        parts.append(event["calendar"])
    return " · ".join(p for p in parts if p)


def _categories_row(categories) -> Gtk.Widget:
    flow = Adw.WrapBox(child_spacing=6, line_spacing=6)
    for name in categories[:12]:
        pill = Gtk.Label(label=name, margin_top=2, margin_bottom=2,
                         margin_start=8, margin_end=8)
        pill.add_css_class("caption")
        frame = Gtk.Box()
        frame.add_css_class("cloudy-pill")
        frame.add_css_class("cloudy-category")
        frame.append(pill)
        flow.append(frame)
    return flow


def _attachments_section(attachments, on_attachment) -> Gtk.Widget:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=8)
    head = Gtk.Label(label=_("Attachments"), xalign=0)
    head.add_css_class("heading")
    box.append(head)
    flow = Adw.WrapBox(child_spacing=6, line_spacing=6)
    for att in attachments:
        btn = Gtk.Button()
        inner = Gtk.Box(spacing=6)
        inner.append(Gtk.Image.new_from_icon_name("mail-attachment-symbolic"))
        inner.append(Gtk.Label(label=att.get("name") or _("attachment"),
                               ellipsize=Pango.EllipsizeMode.MIDDLE,
                               max_width_chars=28))
        btn.set_child(inner)
        if att.get("url") and not att.get("downloadable"):
            btn.set_tooltip_text(_("Open in the browser"))
            btn.connect("clicked", lambda *_a, u=att["url"]: _open_uri(u))
        elif on_attachment is not None:
            btn.connect("clicked", lambda *_a, a=att: on_attachment(a))
        else:
            btn.set_sensitive(False)
        flow.append(btn)
    box.append(flow)
    return box


def build_invite_card(invite: dict, on_rsvp) -> Gtk.Widget:
    """The meeting-invite panel shown in an invite email: a status heading
    (new / updated / canceled), the event when/where, a Join button, then the
    Accept/Tentative/Decline bar. ``invite`` is the parsed iMIP dict from
    ``core.ics`` (iCalendar date fields); ``on_rsvp(action)`` answers it."""
    cancelled = invite.get("method") == "CANCEL" or invite.get("status") == "CANCELLED"
    if cancelled:
        heading, accent = _("Meeting canceled"), "error"
    elif invite.get("sequence"):
        heading, accent = _("Updated invitation"), "warning"
    else:
        heading, accent = _("Meeting invitation"), None

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=4)
    head = Gtk.Label(label=heading, xalign=0)
    head.add_css_class("heading")
    if accent:
        head.add_css_class(accent)
    box.append(head)

    when = _ical_when(invite.get("dtstart", ""), invite.get("dtend", ""),
                      invite.get("all_day", False))
    if when:
        box.append(_meta_row("x-office-calendar-symbolic", when))
    if invite.get("location"):
        box.append(_meta_row("mark-location-symbolic", invite["location"]))

    if not cancelled and invite.get("join_url"):
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, margin_top=4)
        join = Gtk.Button(label=_("Join meeting"))
        join.add_css_class("suggested-action")
        join.connect("clicked", lambda *_a: _open_uri(invite["join_url"]))
        actions.append(join)
        box.append(actions)

    if not cancelled:
        box.append(build_rsvp_bar(invite.get("my_response"), on_rsvp))
    elif on_rsvp is not None:
        # A cancellation should also clear the staged copy on the calendar.
        remove = Gtk.Button(label=_("Remove from calendar"),
                            halign=Gtk.Align.START, margin_top=4)
        remove.add_css_class("destructive-action")
        remove.connect("clicked", lambda *_a: on_rsvp("removeCancelled"))
        box.append(remove)
    return box


def build_rsvp_bar(response, on_rsvp, *, title: str | None = None,
                   rich: bool = False, can_propose: bool = False,
                   series: bool = False, start: str = "", end: str = "",
                   all_day: bool = False) -> Gtk.Widget:
    """Accept / Tentative / Decline buttons with a one-line status above them
    (mirroring Teams' "✓ Accepted"). Shared by the calendar event detail and the
    Mail view's meeting-invite bar. ``on_rsvp(action)`` gets the raw action name
    (accept | tentativelyAccept | decline).

    ``rich=True`` (the calendar detail) adds Outlook's response options and
    calls ``on_rsvp(action, comment=…, send=…, series=…, proposed=…)``: an
    optional message, "send a response" (off = answer silently), "the whole
    series" for an occurrence, and — when ``can_propose`` — a new time
    proposed with Tentative/Decline (``proposed`` = naive local
    ``(start, end)`` datetimes, else ``None``)."""
    current = _norm_response(response)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=4)
    if title:
        head = Gtk.Label(label=title, xalign=0)
        head.add_css_class("heading")
        box.append(head)

    icon, label, accent = _RESP_META[current]
    status = _meta_row(icon, _("Your response: %s") % label
                       if current != "none" else _("You haven't replied yet"))
    status.get_last_child().add_css_class(accent)
    status.get_last_child().remove_css_class("dim-label")
    box.append(status)

    message = send = whole = None
    if rich:
        message = Gtk.Entry(placeholder_text=_("Add a message (optional)"),
                            hexpand=True)
        box.append(message)
        opts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        send = Gtk.CheckButton(label=_("Send a response"), active=True,
                               tooltip_text=_("Off: answer without notifying "
                                              "the organizer"))
        opts.append(send)
        if series:
            whole = Gtk.CheckButton(label=_("Respond to the whole series"))
            opts.append(whole)
        box.append(opts)

    def fire(action, proposed=None):
        if not rich:
            on_rsvp(action)
            return
        on_rsvp(action, comment=message.get_text().strip(),
                send=send.get_active() or proposed is not None,
                series=bool(whole is not None and whole.get_active()),
                proposed=proposed)

    rsvp = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    rsvp.add_css_class("linked")
    for action, btn_label, state in _RSVP:
        btn = Gtk.Button(label=btn_label)
        if current == _norm_response(state):
            btn.add_css_class("suggested-action")
        btn.connect("clicked", lambda _b, a=action: fire(a))
        rsvp.append(btn)
    box.append(rsvp)

    if rich and can_propose and not all_day:
        box.append(_propose_box(start, end, fire))
    return box


def _propose_box(start: str, end: str, fire) -> Gtk.Widget:
    """'Propose a new time' — a day + from/to, sent with Tentative/Decline."""
    from .event_compose import DateButton
    from .event_time import parse_hhmm, parse_naive

    s_dt = parse_naive(start) or datetime.now().replace(minute=0, second=0)
    e_dt = parse_naive(end) or (s_dt + timedelta(hours=1))
    expander = Gtk.Expander(label=_("Propose a new time"))
    inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6)
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    day = DateButton(s_dt.date())
    from_e = Gtk.Entry(text=s_dt.strftime("%H:%M"), width_chars=5, max_length=5)
    to_e = Gtk.Entry(text=e_dt.strftime("%H:%M"), width_chars=5, max_length=5)
    row.append(day)
    row.append(from_e)
    row.append(Gtk.Label(label="–"))
    row.append(to_e)
    inner.append(row)
    buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

    def propose(action):
        d = day.get_date()
        sh, sm = parse_hhmm(from_e.get_text(), (s_dt.hour, s_dt.minute))
        eh, em = parse_hhmm(to_e.get_text(), (e_dt.hour, e_dt.minute))
        new_s = datetime(d.year, d.month, d.day, sh, sm)
        new_e = datetime(d.year, d.month, d.day, eh, em)
        if new_e <= new_s:
            new_e = new_s + (e_dt - s_dt if e_dt > s_dt else timedelta(hours=1))
        fire(action, (new_s, new_e))

    for action, label in (("tentativelyAccept", _("Propose · Tentative")),
                          ("decline", _("Propose · Decline"))):
        btn = Gtk.Button(label=label)
        btn.connect("clicked", lambda _b, a=action: propose(a))
        buttons.append(btn)
    inner.append(buttons)
    expander.set_child(inner)
    return expander


def _responses_section(attendees: list) -> Gtk.Widget:
    """A compact attendee response tracker: a tally line, then attendees as small
    pills grouped by status (accepted / tentative / declined / no reply) in a
    wrapping flow — dense and scannable rather than a tall full-width list.
    This consolidates the scattered meeting accept/decline notification emails."""
    counts = {k: 0 for k in _RESP_ORDER}
    groups: dict[str, list] = {k: [] for k in _RESP_ORDER}
    for a in attendees:
        if isinstance(a, dict):
            name, resp = a.get("name", ""), _norm_response(a.get("response"))
        else:  # tolerate the old list[str] shape
            name, resp = a, "none"
        counts[resp] += 1
        groups[resp].append(name)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=8)
    head = Gtk.Label(label=_("Responses"), xalign=0)
    head.add_css_class("heading")
    box.append(head)
    tally = " · ".join(
        f"{counts[k]} {_RESP_META[k][1].lower()}" for k in _RESP_ORDER if counts[k])
    if tally:
        box.append(_meta_row("system-users-symbolic", tally))

    # One wrapping group per non-empty status, in priority order.
    for status in _RESP_ORDER:
        names = groups[status]
        if not names:
            continue
        label_txt = _RESP_META[status][1]
        section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        cap = Gtk.Label(label=f"{label_txt} · {len(names)}", xalign=0)
        cap.add_css_class("cloudy-meta")
        section.append(cap)
        # Adw.WrapBox: plain wrapping layout — unlike Gtk.FlowBox it doesn't wrap
        # each pill in a selectable/hoverable child (that was the odd padded
        # highlight around each name).
        flow = Adw.WrapBox(child_spacing=6, line_spacing=6)
        for name in names[:40]:
            flow.append(_attendee_pill(name, status))
        section.append(flow)
        box.append(section)
    return box


def _attendee_pill(name: str, status: str) -> Gtk.Widget:
    icon_name, _label, accent = _RESP_META[status]
    pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    pill.add_css_class("cloudy-pill")
    dot = Gtk.Image.new_from_icon_name(icon_name)
    dot.set_pixel_size(12)
    dot.add_css_class(accent)
    dot.set_margin_start(6)
    pill.append(dot)
    label = Gtk.Label(label=esc(sender_name(name)) or _("(unknown)"), use_markup=True,
                      ellipsize=Pango.EllipsizeMode.END, max_width_chars=24,
                      margin_top=4, margin_bottom=4, margin_end=8)
    pill.append(label)
    return pill


def _meta_row(icon: str, text: str) -> Gtk.Widget:
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    img = Gtk.Image.new_from_icon_name(icon)
    img.add_css_class("dim-label")
    img.set_valign(Gtk.Align.START)
    row.append(img)
    label = Gtk.Label(label=text, xalign=0, wrap=True, hexpand=True)
    label.add_css_class("dim-label")
    row.append(label)
    return row


def _short_day(day: str) -> str:
    """'30 Aug' — the conversational month style ``format.relative_time``
    uses, so multi-day spans read native next to the rest of the app."""
    try:
        return date.fromisoformat(day).strftime("%-d %b")
    except ValueError:
        return day


def _multi_day_end(start: str, end: str, all_day: bool) -> str:
    """The inclusive last day of a multi-day event; '' when the event stays
    within one day or the stamps don't parse.

    Inputs are the normalized naive-local strings the calendar views use.
    All-day events use date-only strings — Google's end is the inclusive last
    day, but Graph's ends at the midnight AFTER the last covered day
    (iCal-style exclusive), so those step back one day. The same convention
    ``month_grid.expand_days`` applies when spreading chips."""
    first, last = (start or "")[:10], (end or "")[:10]
    try:
        d_first, d_last = date.fromisoformat(first), date.fromisoformat(last)
    except ValueError:
        return ""
    if (all_day and d_last > d_first
            and (end or "").partition("T")[2][:8] == "00:00:00"):
        d_last -= timedelta(days=1)  # Graph's exclusive midnight END convention
    return d_last.isoformat() if d_last > d_first else ""


def _span_when(first: str, last: str, start_t: str, end_t: str) -> str:
    """'30 Aug, 15:00 – 31 Aug, 09:00' — both days spelled out because the
    times belong to different days."""
    return _("%(day)s, %(from)s – %(end_day)s, %(to)s") % {
        "day": _short_day(first), "from": start_t,
        "end_day": _short_day(last), "to": end_t}


def _format_when(start: str, end: str, all_day: bool) -> str:
    if not start:
        return ""
    first, has_time = start[:10], "T" in start
    last = _multi_day_end(start, end, all_day)
    if not has_time:
        # Date-only (Google all-day) stamps: bare start on a single day, the
        # pretty span when the event covers several.
        return f"{_short_day(first)} – {_short_day(last)}" if last else start
    if all_day:
        if last:
            return _("%(first)s – %(last)s · All day") % {
                "first": _short_day(first), "last": _short_day(last)}
        return _("%s · All day") % first
    start_t = start.partition("T")[2][:5]
    end_t = end.partition("T")[2][:5] if end and "T" in end else ""
    if last:  # crosses midnight — spell out both days ("Aug 30, 15:00 – …")
        return _span_when(first, last, start_t, end_t)
    return f"{first} · {start_t}–{end_t}" if end_t else f"{first} · {start_t}"


def _ical_dt(value: str) -> datetime | None:
    """Parse a basic-format iCalendar date/date-time (``20260623`` or
    ``20260623T140000[Z]``). A trailing ``Z`` is UTC; otherwise it's treated as
    local (TZID params are stripped upstream, so the wall-clock time is shown)."""
    txt = (value or "").strip()
    try:
        if "T" not in txt:
            return datetime.strptime(txt, "%Y%m%d")
        utc = txt.endswith("Z")
        dt = datetime.strptime(txt.rstrip("Z"), "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone() if utc else dt


def _ical_when(dtstart: str, dtend: str, all_day: bool) -> str:
    """A 'when' line for an iMIP invite, in the same shape as ``_format_when``."""
    start = _ical_dt(dtstart)
    if start is None:
        return ""
    first = start.strftime("%Y-%m-%d")
    end = _ical_dt(dtend)
    end_day = end.date() if end is not None else None
    if all_day:
        # RFC 5545: a DATE DTEND is the day AFTER the last covered day.
        if end_day is not None and end_day > start.date():
            end_day -= timedelta(days=1)
        if end_day is not None and end_day > start.date():
            return _("%(first)s – %(last)s · All day") % {
                "first": _short_day(first), "last": end_day.strftime("%-d %b")}
        return _("%s · All day") % first
    start_t = start.strftime("%H:%M")
    if end is None:
        return f"{first} · {start_t}"
    end_t = end.strftime("%H:%M")
    if end.date() > start.date():
        return _span_when(first, end.strftime("%Y-%m-%d"), start_t, end_t)
    return f"{first} · {start_t}–{end_t}"
