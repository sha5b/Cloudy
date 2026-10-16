# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Activity — a per-account notifier feed (the app's "what happened" surface).

Shown in the account header's **Activity** panel (the bell button — an
Adw.OverlaySplitView sidebar on the right, full width on a narrow window); it
used to be a tab of its own. It aggregates the
streams the account exposes into Dashboard-style grouped sections: events
happening now, invites awaiting a reply, mentions/reactions, recent mail,
upcoming events and recent chats. There is no single Graph/Google "activity feed"
API, so we synthesize it from the same list calls the rest of the app uses; each
row deep-links into the matching tab.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from gettext import gettext as _

from gi.repository import Adw, Gtk, Pango

from .format import esc, parse_iso_utc, relative_time, sender_name
from .metrics import SPACE_L, SPACE_M
from .source_nav import friendly_error, run_async

_ISO = "%Y-%m-%dT%H:%M:%SZ"
# kind → icon for the row prefix (when the item doesn't warrant an accent dot).
_KIND_ICON = {
    "mail": "mail-unread-symbolic",
    "event": "x-office-calendar-symbolic",
    "invite": "x-office-calendar-symbolic",
    "chat": "user-available-symbolic",
    "reaction": "emote-love-symbolic",
    "mention": "user-available-symbolic",
}
# Activity kinds that deep-link into the Chat tab.
_CHAT_KINDS = {"chat", "reaction", "mention"}


class ActivityView(Adw.Bin):
    __gtype_name__ = "CloudyActivityView"

    def __init__(self, window, account, *, on_items=None, columns: int = 2):
        """``on_items(items)`` is called whenever a feed is rendered (the
        header bell derives its badge from it). ``columns``: at most this
        many feed columns (the side panel is narrow: 1)."""
        super().__init__()
        self._window = window
        self._account = account
        self._on_items = on_items
        self._max_columns = max(1, columns)
        self._panel = self._max_columns == 1  # the header's side panel
        self._has_data = False  # a feed has been rendered at least once
        self._items: list[dict] = []
        self._narrow = False  # one column instead of two

        # Two feed columns need ~720px; below that stack them in one column
        # (two squeezed 150px columns on a phone-width window were unreadable).
        self._frame = Adw.BreakpointBin(width_request=300, height_request=200)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        narrow.connect("apply", lambda *_a: self._set_narrow(True))
        narrow.connect("unapply", lambda *_a: self._set_narrow(False))
        self._frame.add_breakpoint(narrow)
        super().set_child(self._frame)

        self._set_status("content-loading-symbolic", _("Loading activity…"))
        self._load_async()

    # The visible content (feed or status page) lives inside the breakpoint
    # frame; these keep the Adw.Bin child API pointing at it.
    def set_child(self, child) -> None:
        self._frame.set_child(child)

    def get_child(self):
        return self._frame.get_child()

    def _set_narrow(self, narrow: bool) -> None:
        if narrow == self._narrow:
            return
        self._narrow = narrow
        if self._has_data:
            self._render(self._items)

    def refresh_live(self) -> None:
        """Re-pull the feed in place (no loading flicker). Called by the notifier
        when its poll spots new mail/chat, so the feed updates on its own."""
        self._load_async(force=True)

    # -- loading ----------------------------------------------------------
    def _cache_key(self) -> str:
        return f"{self._account.id}:activity"

    def _load_async(self, *, force: bool = False) -> None:
        account = self._account
        # Stale-while-revalidate like Mail/Calendar: render the cached feed
        # instantly (re-timestamping nothing), then refetch when stale — or
        # always, for a notifier-driven refresh. Without this every notifier
        # push flashed the loading page.
        cached = self._window.get_application().cache.get(self._cache_key())
        if cached is not None:
            self._render(cached[0])
            if cached[1] and not force:
                return  # fresh; skip the fetch

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), account)
            return _collect_feed(client)

        run_async(work, self._on_loaded)

    def _on_loaded(self, items, error) -> bool:
        # A transient failure on a notifier-driven refresh must not wipe a feed
        # that's already on screen — only the first load swaps to a full-page
        # status (and an empty result here almost always means every guarded
        # stream failed, not that the user caught up on everything).
        if error or not items:
            if self._has_data:
                if error:
                    self._window.add_toast(_("Couldn't refresh activity."))
                return False
            if error:
                self._set_status("dialog-error-symbolic",
                                 _("Couldn't Load Activity"), friendly_error(error))
            else:
                self._set_status("object-select-symbolic", _("You're All Caught Up"),
                                 _("New mail, invites and messages will show up here."))
            return False
        self._window.get_application().cache.set(self._cache_key(), items)
        self._render(items)
        return False

    def _render(self, items) -> None:
        self._has_data = True
        self._items = items
        self.set_child(self._build_feed(items))
        if self._on_items is not None:
            self._on_items(items)

    def _set_status(self, icon, title, description="") -> None:
        # StatusPage parses the description as Pango markup — escape it, or a
        # raw server error ('&', '<' in JSON/HTML payloads) renders blank. The
        # title is plain text (escaping it would show a literal "&amp;").
        page = Adw.StatusPage(icon_name=icon, title=title)
        if description:
            page.set_description(esc(description))
        page.set_vexpand(True)
        self.set_child(page)

    # -- grouped sections (Dashboard style) ------------------------------
    def _build_feed(self, items: list[dict]) -> Gtk.Widget:
        live = [it for it in items if it.get("live")]
        sections = [
            (_("Happening Now"), _("Events going on right now."), live),
            (_("Needs Your Reply"), _("Invitations waiting for a response."),
             [it for it in items if it["kind"] == "invite" and not it.get("live")]),
            (_("Mentions & Reactions"), _("Where you were mentioned or reacted to."),
             [it for it in items if it["kind"] in ("mention", "reaction")]),
            (_("Mail"), _("Recent messages."),
             [it for it in items if it["kind"] == "mail"]),
            (_("Calendar"), _("Upcoming events."),
             [it for it in items if it["kind"] == "event" and not it.get("live")]),
            (_("Chats"), _("Recent conversations."),
             [it for it in items if it["kind"] == "chat"]),
        ]
        # Drop the empty sections; what's left is laid into up to two balanced
        # columns (like the Overview). Each column is its own vertical box, so a
        # short section keeps its natural height. (A homogeneous FlowBox — the
        # previous approach — stretched *every* child to the tallest section's
        # height, leaving a huge empty gap under each short one.)
        filled = [(t, d, rows) for t, d, rows in sections if rows]
        n_cols = 1 if self._narrow else (min(self._max_columns, len(filled)) or 1)
        columns = [Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACE_L,
                           valign=Gtk.Align.START, hexpand=True)
                   for _ in range(n_cols)]
        heights = [0] * n_cols
        for title, description, rows in filled:
            # Greedy balance: each section joins the currently shortest column.
            idx = heights.index(min(heights))
            # The side panel is narrow: no per-section blurb there.
            group = Adw.PreferencesGroup(title=esc(title), hexpand=True,
                                         valign=Gtk.Align.START)
            if not self._panel:
                group.set_description(esc(description))
            for item in rows[:30]:
                group.add(self._row(item))
            columns[idx].append(group)
            heights[idx] += min(len(rows), 30) + 2  # +2 ≈ the title/description

        grid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=SPACE_L,
                       homogeneous=n_cols > 1, valign=Gtk.Align.START)
        grid.add_css_class("cloudy-section")
        for col in columns:
            grid.append(col)
        for side in ("top", "bottom", "start", "end"):
            getattr(grid, f"set_margin_{side}")(SPACE_M if self._panel else SPACE_L)
        return Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                  vexpand=True, child=grid)

    def _row(self, item: dict) -> Adw.ActionRow:
        row = Adw.ActionRow(title=esc(item["title"]), subtitle=esc(item["subtitle"]))
        row.set_title_lines(2 if self._panel else 1)
        row.set_subtitle_lines(2)
        # An attention item (unread / needs-action / live) leads with an accent
        # dot; everything else with its kind icon.
        if item.get("attention"):
            dot = Gtk.Image.new_from_icon_name("media-record-symbolic")
            dot.add_css_class("accent")
            row.add_prefix(dot)
        else:
            row.add_prefix(Gtk.Image.new_from_icon_name(
                _KIND_ICON.get(item["kind"], "dialog-information-symbolic")))
        when = relative_time(item["when"]) if item.get("when") else ""
        if when:
            lbl = Gtk.Label(label=when, valign=Gtk.Align.CENTER)
            lbl.add_css_class("caption")
            lbl.add_css_class("dim-label")
            if not self._panel:  # a narrow panel wraps the title instead
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
            row.add_suffix(lbl)
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.set_activatable(True)
        row.connect("activated", lambda _r, it=item: self._open(it))
        return row

    # -- activation (deep-link into the matching tab) ---------------------
    def _open(self, item: dict) -> None:
        kind, id_ = item["kind"], item["id"]
        if kind == "mail":
            self._window.open_mail(self._account, id_)
        elif kind in ("event", "invite"):
            self._window.open_calendar_event(self._account, id_)
        elif kind in _CHAT_KINDS:
            self._window.open_chat(self._account, id_)


def attention_count(items, seen: str = "") -> int:
    """The bell badge: what needs *you* — invitations awaiting a reply, plus
    @mentions and reactions newer than ``seen`` (an ISO-8601 UTC stamp: when
    the Activity panel was last opened; "" = never). Unread mail and chats
    are left out: the Mail and Chat tabs carry their own badges."""
    seen_dt = parse_iso_utc(seen) if seen else None
    n = 0
    for it in items or ():
        kind = it.get("kind")
        if kind == "invite" and it.get("attention"):
            n += 1
        elif kind in ("mention", "reaction"):
            when = parse_iso_utc(it.get("when") or "")
            if seen_dt is None or (when is not None and when > seen_dt):
                n += 1
    return n


def _is_live(start: str, end: str, all_day: bool) -> bool:
    """True when an event spans the current moment (start ≤ now ≤ end).

    Event times are naive LOCAL wall-clock (Graph's Prefer: outlook.timezone,
    Google normalized to match) — ``parse_iso_utc`` reads them as local.
    Treating them as UTC skewed "Live now" by the local UTC offset."""
    if all_day:
        return False
    s, e = parse_iso_utc(start), parse_iso_utc(end)
    return s is not None and e is not None and s <= datetime.now(timezone.utc) <= e


def _order_feed(items: list[dict], cap: int = 60) -> list[dict]:
    """Recent things (mail/chats/mentions) newest first, capped; calendar items
    soonest first, already-ended ones dropped. Events lie up to two weeks in
    the FUTURE, so a single newest-first sort put the furthest event at the
    top of "Upcoming" and let a busy calendar crowd mail and chats out of the
    shared cap."""
    def ts(it):
        when = it.get("when") or ""
        dt = parse_iso_utc(when)
        if dt is None and len(when) >= 10:  # all-day "YYYY-MM-DD": local midnight
            try:
                dt = datetime.strptime(when[:10], "%Y-%m-%d").astimezone()
            except ValueError:
                dt = None
        return dt.timestamp() if dt is not None else None

    now = datetime.now(timezone.utc).timestamp()
    recent, upcoming = [], []
    for it in items:
        if it["kind"] in ("event", "invite"):
            end = parse_iso_utc(it.get("end") or "")
            if end is not None and end.timestamp() < now:
                continue  # already over — not "upcoming" / not answerable
            upcoming.append(it)
        else:
            recent.append(it)
    # Items without a timestamp sink to the bottom.
    recent.sort(key=lambda it: ts(it) or float("-inf"), reverse=True)
    upcoming.sort(key=lambda it: ts(it) or float("inf"))
    return recent[:cap] + upcoming[:cap]


def _collect_feed(client) -> list[dict]:
    """Pull each available stream (mail / calendar / chat) and merge them into one
    time-sorted feed. Each stream is guarded so an unavailable one (e.g. Chat on a
    consumer account) just contributes nothing instead of sinking the whole feed."""
    items: list[dict] = []

    try:
        for m in client.list_messages(limit=12):
            items.append({
                "kind": "mail",
                "id": m["id"],
                "title": sender_name(m.get("from", "")) or _("(unknown sender)"),
                "subtitle": m.get("subject") or _("(no subject)"),
                "when": m.get("received", ""),
                "attention": not m.get("is_read", True),
            })
    except Exception:  # noqa: BLE001
        pass

    try:
        now = datetime.now(timezone.utc)
        start = (now - timedelta(days=2)).strftime(_ISO)
        end = (now + timedelta(days=14)).strftime(_ISO)
        for e in client.list_events(start, end, limit=30):
            resp = (e.get("response") or "").lower()
            pending = resp in ("notresponded", "needsaction")
            live = _is_live(e.get("start", ""), e.get("end", ""), e.get("all_day"))
            items.append({
                "kind": "invite" if pending else "event",
                "id": e["id"],
                "title": e.get("subject") or _("(no title)"),
                "subtitle": (_("● Live now") if live else
                             _("Invitation — needs your reply") if pending
                             else (e.get("location") or _("Event"))),
                "when": e.get("start", ""),
                "end": e.get("end", ""),
                "attention": pending or live,
                "live": live,
            })
    except Exception:  # noqa: BLE001
        pass

    try:
        for c in client.list_chats(limit=20):
            preview = c.get("preview") or _("(no preview)")
            items.append({
                "kind": "chat",
                "id": c["id"],
                "title": c.get("name") or _("Conversation"),
                "subtitle": preview,
                "when": c.get("last_at", ""),
                "attention": bool(c.get("unread")),
            })
    except Exception:  # noqa: BLE001
        pass

    # Teams-style targeted activity: reactions on your messages and @mentions of
    # you. Microsoft only — the method is absent on the Google client (no Chat
    # API on consumer Gmail), so AttributeError just skips it.
    try:
        for a in client.recent_chat_activity():
            who = a.get("who") or _("Someone")
            text = a.get("text") or ""
            if a["kind"] == "reaction":
                emoji = a.get("emoji") or "❤"
                title = _("%s reacted %s to your message") % (who, emoji)
            else:
                title = _("%s mentioned you") % who
            items.append({
                "kind": a["kind"],
                "id": a["chat_id"],
                "title": title,
                "subtitle": text or _("in chat"),
                "when": a.get("when", ""),
                "attention": True,
            })
    except Exception:  # noqa: BLE001
        pass

    return _order_feed(items)
