# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Desktop notifications for new mail, upcoming events and channel posts.

A small background poller that runs on the GTK main loop (network work is
off-loaded to threads) and raises ``Gio.Notification``s through the application.
Clicking a notification activates the app and deep-links to the message/calendar
(see the ``notify-open-*`` actions in ``application.py``).

Best-effort and self-contained: it never touches the views and silently skips
accounts it can't reach. Honours the ``notifications-enabled`` GSetting.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Gio, GLib

from .interfaces import capabilities_of
# Display/parse helpers shared with the views (format.py is GTK-free).
from ..widgets.format import parse_iso_utc, sender_name

# How often to poll, and how far ahead an event must be to trigger a reminder.
_POLL_SECONDS = 120
_FIRST_POLL_SECONDS = 12
_REMINDER_WINDOW = timedelta(minutes=15)
_MAX_MAIL_PER_TICK = 4  # don't flood on a busy inbox
# Pending meeting invitations: how far ahead to look for events you haven't
# answered yet (drives the Calendar tab badge + "You're invited" banner), and
# how often to sweep that window (it's a wider, heavier query than the
# next-hour reminder poll, so it runs on its own slower cadence).
_INVITE_WINDOW = timedelta(days=14)
_INVITE_POLL_SECONDS = 600
# Batch routine (tier-2) banners into one summary on this cadence, instead of
# pinging per message (Iqbal & Bailey 2008 breakpoint deferral). Only active at
# notify-level 'digest'; the queue is held while DND/quiet hours are on.
_DIGEST_SECONDS = 600
# Starred-channel sweep: Teams channel posts are starred-channel-scoped ambient
# chatter, less time-critical than 1:1 chats, so the sweep piggybacks on the
# steady _tick cadence behind its own slower throttle (the same shape as the
# invite sweep) — one newest-page request per starred channel per cycle, which
# stays bounded by how many channels the user starred and keeps clear of
# Graph's aggressive channel-message throttling.
_CHANNEL_POLL_SECONDS = 240
# "X reacted 👍 to your message": a modified-since sweep over the most recently
# active Teams chats (reactions don't move a chat's last-message stamp, so the
# chat-list poll can't see them). Bounded: at most _REACTION_MAX_CHATS requests
# per sweep, one sweep per _REACTION_POLL_SECONDS per account.
_REACTION_POLL_SECONDS = 240
_REACTION_MAX_CHATS = 10
_REACTION_BASELINE = timedelta(minutes=5)


# One parser/formatter for the whole app: format.parse_iso_utc handles Graph's
# 7-digit fractional seconds and bare dates (returns None — no minute-level
# reminder for all-day events); sender_name normalizes 'Name <addr>'.
_parse_dt = parse_iso_utc
_short_sender = sender_name


def _stamp_newer(a: str, b: str) -> bool:
    """Whether ISO stamp ``a`` is strictly newer than ``b``. Parsed as UTC
    where possible — Graph's fractional-second digits (``…12.345Z``) break raw
    lexical order against whole-second stamps (``…12Z``); an unparseable ``a``
    falls back to a string compare, an empty one is never newer."""
    da = _parse_dt(a)
    if da is None:
        return bool(a) and a > b
    db = _parse_dt(b)
    return db is None or da > db


def _newest_post(posts) -> dict | None:
    """The newest content row on a channel page — root posts *and* their
    replies (a fresh reply under an older thread is still new activity) —
    skipping system event rows ("Call started", membership changes) and
    deleted tombstones: those are bookkeeping and must neither watermark
    nor announce. The page is oldest-last, but we compare stamps so a newer
    reply on an older root post wins too."""
    tip = None
    for p in posts:
        for r in [p] + list(p.get("replies") or ()):
            if r.get("system") or r.get("deleted"):
                continue
            if tip is None or _stamp_newer(r.get("sent", ""),
                                           tip.get("sent", "")):
                tip = r
    return tip


def new_reactions_on_mine(rows, since: str, seen: set) -> list:
    """Reactions by other people on MY messages that are new since ``since``.

    ``rows`` are chat-message rows (``chat_messages_modified_since`` shape);
    each reaction entry carries ``reactors`` ``[{id, name, at}]`` (my own
    reactions are never listed there). A reaction counts once: its key
    ``message/emoji/user`` is added to ``seen``. Only reactions *created*
    after ``since`` qualify — a modified message returns all its reactions,
    and the old ones must not re-announce when someone adds a new one.
    Returns ``[(row, emoji, reactor)]``."""
    out = []
    for row in rows or ():
        if not row.get("is_mine") or row.get("deleted") or row.get("system"):
            continue
        for r in row.get("reactions") or ():
            emoji = r.get("emoji", "")
            for who in r.get("reactors") or ():
                key = f"{row.get('id')}/{emoji}/{who.get('id') or who.get('name')}"
                if key in seen:
                    continue
                seen.add(key)
                at = who.get("at", "")
                if since and at and not _stamp_newer(at, since):
                    continue  # predates the watermark: old reaction, stay quiet
                out.append((row, emoji, who))
    return out


class NotificationManager:
    # Bound how many IDs we remember per account to prevent unbounded growth in
    # long-running background sessions.
    _MAX_SEEN_MAIL = 2000
    _MAX_SEEN_EVENTS = 500
    _MAX_SEEN_CHAT = 500
    _MAX_NOTIFIED_EVENTS = 500

    def __init__(self, app):
        self._app = app
        self._seen_mail: dict[str, set] = {}      # account id -> {message id}
        self._primed: set = set()                 # accounts whose baseline is set
        self._notified_events: set = set()        # f"{acct}:{event id}"
        self._seen_events: dict[str, set] = {}     # account id -> {event id} last poll
        self._unread: dict[str, int] = {}         # account id -> inbox unread count
        self._pending_invites: dict[str, int] = {}  # account id -> unanswered invites
        self._seen_invites: dict[str, set] = {}    # account id -> {event id} notified
        self._invite_polled: dict[str, float] = {}  # account id -> last sweep (monotonic)
        self._seen_chat: dict[str, dict] = {}     # account id -> {chat id: last_at}
        self._chat_unread: dict[str, set] = {}    # account id -> {chat id with new msgs}
        self._channel_polled: dict[str, float] = {}  # account id -> last sweep (monotonic)
        self._channel_seen: dict[str, dict] = {}  # account id -> {channel id: last sent}
        self._channel_unread: dict[str, set] = {}  # account id -> {channel id w/ new posts}
        self._digest: dict[str, dict] = {}        # account id -> pending tier-2 summary
        self._busy: set = set()                   # "{kind}:{account id}" polls in flight
        self._open_chat: tuple | None = None      # (account id, chat id) on screen
        # Reaction sweep: per-account {chat id: modified watermark}, the set of
        # reaction keys already seen, the last sweep time, and accounts whose
        # tenant rejected the modified-since filter (sweep disabled).
        self._reaction_marks: dict[str, dict] = {}
        self._reaction_seen: dict[str, set] = {}
        self._reaction_polled: dict[str, float] = {}
        self._reaction_off: set = set()
        self._timer = None
        self._digest_timer = None
        self._prime_source = None

    def _main_window(self):
        """The main CloudyWindow, wherever focus is. ``props.active_window``
        tracks *focus*, so while a non-modal composer/viewer is focused it
        returns that window instead — and badge pushes were silently dropped
        (nothing re-seeds them until a later poll lands with the main window
        focused)."""
        for win in self._app.get_windows():
            if hasattr(win, "set_account_unread"):
                return win
        return None

    def _spawn(self, key: str, work, on_done) -> None:
        """Run one poll worker per (kind, account). Under provider throttling a
        poll can legally outlive the tick interval; without this guard identical
        polls stack up and worsen the throttling that delayed them."""
        if key in self._busy:
            return
        self._busy.add(key)

        def done(result, error):
            self._busy.discard(key)
            return on_done(result, error)

        threading.Thread(target=self._run, args=(work, done), daemon=True).start()

    def unread_count(self, account_id: str) -> int:
        """Last-polled inbox unread count for an account (0 until first poll)."""
        return self._unread.get(account_id, 0)

    def mark_mail_read(self, account_id: str, message_id: str | None = None) -> None:
        """Lower the cached inbox unread count and withdraw the desktop banner."""
        if message_id:
            try:
                self._app.withdraw_notification(f"mail-{account_id}-{message_id}")
            except Exception:  # noqa: BLE001 - withdrawing is best-effort
                pass
        current = self._unread.get(account_id, 0)
        if current <= 0:
            return
        self._unread[account_id] = current - 1
        win = self._main_window()
        if win is not None:
            win.set_account_unread(account_id, self._unread[account_id])

    def pending_invites_count(self, account_id: str) -> int:
        """Meeting invitations awaiting an answer in the next two weeks
        (0 until the first invite sweep). Drives the Calendar tab badge."""
        return self._pending_invites.get(account_id, 0)

    def chat_unread_count(self, account_id: str) -> int:
        """Number of chats with unseen new messages (0 until first poll)."""
        return len(self._chat_unread.get(account_id, ()))

    def is_chat_unread(self, account_id: str, chat_id: str) -> bool:
        """Whether a specific chat is flagged unread (so the chat list can show
        the same chats the red badge counts — keeping the two consistent)."""
        return chat_id in self._chat_unread.get(account_id, ())

    def mark_chat_read(self, account_id: str, chat_id: str) -> None:
        """Clear a chat's "new message" mark (called when the user opens it)."""
        seen = self._chat_unread.get(account_id)
        if seen and chat_id in seen:
            seen.discard(chat_id)
            self._push_chat_badge(account_id)

    def set_open_chat(self, account_id: str | None, chat_id: str | None) -> None:
        """Tell the notifier which chat is on screen (None/None when none is).
        New messages in that chat don't badge or banner while the main window
        is focused — the user is literally reading them."""
        self._open_chat = (account_id, chat_id) if account_id and chat_id else None

    def _push_chat_badge(self, account_id: str) -> None:
        win = self._main_window()
        if win is not None and hasattr(win, "set_account_chat_unread"):
            win.set_account_chat_unread(account_id, self.chat_unread_count(account_id))

    def channel_unread_count(self, account_id: str) -> int:
        """Number of starred channels with unseen new posts (0 until the first
        sweep). Drives the Teams tab badge."""
        return len(self._channel_unread.get(account_id, ()))

    def channel_last_seen(self, account_id: str, channel_id: str) -> str:
        """A channel's watermark: the newest post timestamp seen for it
        ("" when none exists yet — callers degrade gracefully). Lets the
        Dashboard's Activity feed tell genuinely new posts from old ones."""
        return self._channel_watermarks(account_id).get(channel_id, "")

    def mark_channel_read(self, account_id: str, channel_id: str) -> None:
        """Clear a channel's "new post" mark (for the Teams view to call when
        the user opens the channel, mirroring mark_chat_read)."""
        unread = self._channel_unread.get(account_id)
        if unread and channel_id in unread:
            unread.discard(channel_id)
            self._push_channel_badge(account_id)

    def note_channel_seen(self, account_id: str, channel_id: str, sent: str) -> None:
        """Record that the user has laid eyes on the channel up to ``sent``
        (its newest post's timestamp), advancing the watermark so a later
        sweep doesn't badge what was already read on screen."""
        if not sent:
            return
        marks = self._channel_watermarks(account_id)
        if not _stamp_newer(sent, marks.get(channel_id, "")):
            return
        marks[channel_id] = sent
        self._save_channel_seen(account_id, marks)

    def _push_channel_badge(self, account_id: str) -> None:
        win = self._main_window()
        if win is not None and hasattr(win, "set_account_channel_unread"):
            win.set_account_channel_unread(
                account_id, self.channel_unread_count(account_id))

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        if self._timer is not None:
            return
        # Prime soon (baseline, no notifications), then poll on a steady cadence.
        # The priming tick is one-shot — return False so it doesn't keep firing
        # every _FIRST_POLL_SECONDS alongside the steady timer (doubling traffic).
        self._prime_source = GLib.timeout_add_seconds(_FIRST_POLL_SECONDS, self._prime_once)
        self._timer = GLib.timeout_add_seconds(_POLL_SECONDS, self._tick)
        self._digest_timer = GLib.timeout_add_seconds(
            _DIGEST_SECONDS, self._flush_digest)

    def stop(self) -> None:
        """Remove all timers and release the GSound context. Called from
        Application.do_shutdown() to avoid leaking background work."""
        if self._prime_source is not None:
            GLib.source_remove(self._prime_source)
            self._prime_source = None
        if self._timer is not None:
            GLib.source_remove(self._timer)
            self._timer = None
        if self._digest_timer is not None:
            GLib.source_remove(self._digest_timer)
            self._digest_timer = None
        if hasattr(self, "_gsound") and self._gsound is not None:
            try:
                self._gsound.close()
            except Exception:  # noqa: BLE001
                pass
            self._gsound = None

    def _prime_once(self) -> bool:
        # Clear the id BEFORE returning False: GLib destroys the source, and a
        # later stop() would otherwise source_remove a stale (recyclable) id.
        self._prime_source = None
        self._tick()
        return False  # GLib removes this source

    def _enabled(self) -> bool:
        try:
            return self._app.settings.get_boolean("notifications-enabled")
        except Exception:  # noqa: BLE001 - never let a settings hiccup crash polling
            return True

    def _bool(self, key: str, default: bool) -> bool:
        try:
            return self._app.settings.get_boolean(key)
        except Exception:  # noqa: BLE001
            return default

    def _str(self, key: str, default: str) -> str:
        try:
            return self._app.settings.get_string(key)
        except Exception:  # noqa: BLE001
            return default

    # -- attention gating (DND / quiet hours / relevance tier) -----------
    # Research (Mark et al. 2008; Iqbal & Bailey 2008) is unambiguous that
    # ill-timed, low-relevance interruptions are the costly ones — so banners are
    # gated by the system DND state, a nightly quiet-hours window, and a
    # relevance tier. Badges/unread counts always update; only the *banner* is
    # suppressed, so nothing is lost — it's just not interruptive.
    def _gnome_notif_settings(self):
        if not hasattr(self, "_gnome_notif"):
            self._gnome_notif = None
            try:
                src = Gio.SettingsSchemaSource.get_default()
                if src is not None and src.lookup(
                        "org.gnome.desktop.notifications", True) is not None:
                    self._gnome_notif = Gio.Settings.new(
                        "org.gnome.desktop.notifications")
            except Exception:  # noqa: BLE001
                self._gnome_notif = None
        return self._gnome_notif

    def _system_dnd_active(self) -> bool:
        if not self._bool("notify-respect-system-dnd", True):
            return False
        try:
            settings = self._gnome_notif_settings()
            # show-banners flips to False while GNOME Do Not Disturb is on.
            return settings is not None and not settings.get_boolean("show-banners")
        except Exception:  # noqa: BLE001
            return False

    def _quiet_hours_active(self) -> bool:
        if not self._bool("quiet-hours-enabled", False):
            return False
        start = self._str("quiet-hours-start", "22:00")
        end = self._str("quiet-hours-end", "08:00")
        if start == end:
            return False
        now = datetime.now().strftime("%H:%M")  # zero-padded → lexical compare ok
        if start < end:
            return start <= now < end
        return now >= start or now < end  # window wraps past midnight

    def _focus_active(self) -> bool:
        """True when banners should be withheld (badges still update)."""
        return self._system_dnd_active() or self._quiet_hours_active()

    def _allowed(self, tier: int) -> bool:
        """Whether a banner of the given relevance tier may show now."""
        if not self._enabled() or self._focus_active():
            return False
        if tier > 1 and self._str("notify-level", "all") != "all":
            return False
        return True

    def _digest_active(self) -> bool:
        """Whether routine (tier-2) alerts are batched into a periodic summary."""
        return self._enabled() and self._str("notify-level", "all") == "digest"

    # -- digest (batched tier-2 banners) ----------------------------------
    def _digest_bucket(self, account) -> dict:
        bucket = self._digest.get(account.id)
        if bucket is None:
            bucket = {"name": account.display_name, "chats": {}, "msgs": 0,
                      "mail": 0, "channels": {}, "chan_msgs": 0}
            self._digest[account.id] = bucket
        return bucket

    def _enqueue_chat(self, account, chat) -> None:
        bucket = self._digest_bucket(account)
        bucket["chats"][chat["id"]] = chat.get("name", "") or _("Chat")
        bucket["msgs"] += 1

    def _enqueue_channel(self, account, pin) -> None:
        bucket = self._digest_bucket(account)
        bucket["channels"][pin.get("id", "")] = (
            f"#{pin.get('name', '') or _('Channel')}")
        bucket["chan_msgs"] += 1

    def _enqueue_mail(self, account) -> None:
        self._digest_bucket(account)["mail"] += 1

    def _flush_digest(self) -> bool:
        if not self._digest:
            return True
        if not self._enabled():
            self._digest.clear()
            return True
        # Hold the queue while DND / quiet hours are on; release once focus clears
        # so a batched summary still surfaces (nothing is silently dropped).
        if self._focus_active():
            return True
        for account_id, bucket in list(self._digest.items()):
            note = self._build_digest(account_id, bucket)
            if note is not None:
                self._app.send_notification(f"digest-{account_id}", note)
            self._digest.pop(account_id, None)
        return True

    def _build_digest(self, account_id: str, bucket: dict):
        parts = []
        if bucket["msgs"]:
            chats = len(bucket["chats"])
            msgs = bucket["msgs"]
            parts.append(_("%(msgs)s in %(chats)s") % {
                "msgs": ngettext("%d new message", "%d new messages", msgs) % msgs,
                "chats": ngettext("%d chat", "%d chats", chats) % chats,
            })
        if bucket.get("chan_msgs"):
            msgs = bucket["chan_msgs"]
            chans = len(bucket.get("channels", {}))
            parts.append(_("%(msgs)s in %(chans)s") % {
                "msgs": ngettext("%d new channel post",
                                 "%d new channel posts", msgs) % msgs,
                "chans": ngettext("%d starred channel",
                                  "%d starred channels", chans) % chans,
            })
        if bucket["mail"]:
            mail = bucket["mail"]
            parts.append(ngettext("%d new email", "%d new emails", mail) % mail)
        if not parts:
            return None
        note = Gio.Notification.new(_("New activity · %s") % bucket["name"])
        note.set_body(" · ".join(parts))
        note.set_icon(self._type_icon("preferences-system-notifications-symbolic"))
        note.set_priority(Gio.NotificationPriority.LOW)
        # An empty id routes to the relevant tab (no single message to deep-link).
        payload = GLib.Variant("s", f"{account_id}\x1f")
        action = ("app.notify-open-chat"
                  if bucket["chats"] or bucket.get("channels")
                  else "app.notify-open-mail")
        note.set_default_action(Gio.Action.print_detailed_name(action, payload))
        return note

    @staticmethod
    def _muted_ids(account, kind: str) -> set:
        return {m.get("id") for m in (getattr(account, "muted_sources", None) or [])
                if m.get("kind") == kind}

    # -- polling ----------------------------------------------------------
    def _tick(self) -> bool:
        if not self._enabled():
            return True
        for account in self._app.registry.accounts():
            if not account.signed_in:
                continue
            module = self._app.engine.get(account.module_id)
            if module is not None and not self._app.engine.is_enabled(account.module_id):
                continue
            caps = capabilities_of(module) if module else []
            if "mail" in caps:
                self._poll_mail(account)
            if "calendar" in caps:
                self._poll_calendar(account)
                self._poll_invites(account)
                # Keep the GNOME Shell / Evolution (EDS) calendar mirror current
                # for *edits* and *deletes*, not just newly-appearing event ids:
                # re-mirror the whole current month on a steady cadence. This is
                # what makes an event changed elsewhere (phone/Outlook) stop
                # showing stale in GNOME. Self-throttled and a no-op when the EDS
                # setting is off.
                try:
                    from ..core.eds_publish import (
                        publish_account_current_month_async)

                    publish_account_current_month_async(self._app, account)
                except Exception:  # noqa: BLE001 - EDS must never break polling
                    pass
            if "chat" in caps:
                self._poll_chat(account)
            # Starred-channel sweep: Teams work/school accounts only. Consumer
            # tenants have no Teams (is_personal), and Google's module carries
            # no "teams" capability, so the caps check already excludes it.
            if ("teams" in caps and account.provider == "microsoft"
                    and not account.is_personal):
                self._poll_channels(account)
        return True  # keep the timer alive

    def _poll_mail(self, account) -> None:
        first_time = account.id not in self._primed

        def work():
            from ..widgets.clients import build_account_client

            client = build_account_client(self._app, account)
            folder = "INBOX" if account.provider == "google" else "inbox"
            messages = client.list_messages(folder)
            try:
                unread = client.inbox_unread()
            except Exception:  # noqa: BLE001 - count is best-effort; fall back
                unread = sum(1 for m in messages if not m.get("is_read", True))
            return (messages, unread)

        self._spawn(f"mail:{account.id}", work,
                    lambda r, e: self._on_mail(account, first_time, r, e))

    def _on_mail(self, account, first_time, result, error) -> bool:
        if error or result is None:
            return False
        messages, unread = result
        self._unread[account.id] = unread
        win = self._main_window()
        if win is not None:
            win.set_account_unread(account.id, unread)
        seen = self._seen_mail.setdefault(account.id, set())
        ids = {m.get("id") for m in messages}
        if first_time:  # baseline only: learn current inbox without notifying
            seen.update(ids)
            self._trim_set(seen, self._MAX_SEEN_MAIL, keep=ids)
            self._primed.add(account.id)
            return False
        fresh = [m for m in messages
                 if m.get("id") not in seen and not m.get("is_read", True)]
        seen.update(ids)
        self._trim_set(seen, self._MAX_SEEN_MAIL, keep=ids)
        # Live-update the open mail list and Activity feed (like the badge, this
        # happens even when the banner is suppressed by DND/quiet hours — nothing
        # is interruptive). Also drop the cached lists so a view opened *later*
        # (or the Dashboard) refetches instead of serving the pre-mail cache.
        if fresh:
            self._invalidate(f"{account.id}:messages:")
            if win is not None:
                if hasattr(win, "refresh_account_mail"):
                    win.refresh_account_mail(account.id)
                if hasattr(win, "refresh_account_activity"):
                    win.refresh_account_activity(account.id)
        immediate = []
        for msg in fresh:
            # Important mail interrupts (tier 1); ordinary mail is ambient (tier 2).
            tier = 1 if msg.get("important") else 2
            if self._allowed(tier):
                immediate.append((msg, tier))
            elif tier > 1 and self._digest_active():
                self._enqueue_mail(account)  # count all routine mail for the digest
        for msg, tier in immediate[:_MAX_MAIL_PER_TICK]:  # but cap live banners
            self._notify_mail(account, msg, tier)
        return False

    def _invalidate(self, prefix: str) -> None:
        """Drop cached lists the poll just proved stale (plus the Dashboard
        aggregate, which folds all accounts)."""
        cache = getattr(self._app, "cache", None)
        if cache is not None:
            cache.invalidate(prefix=prefix)
            cache.invalidate(prefix="dashboard:")

    def _type_icon(self, symbolic_name: str) -> Gio.Icon:
        """A per-kind notification icon (mail / calendar / chat) with the app
        logo as the fallback, so GNOME shows a recognizable glyph like its own
        native apps instead of the same Cloudy logo for everything."""
        return Gio.ThemedIcon.new_from_names(
            [symbolic_name, self._app.application_id])

    def _notify_mail(self, account, msg, tier: int = 2) -> None:
        sender = _short_sender(msg.get("from", "")) or _("Someone")
        subject = msg.get("subject", "") or _("(no subject)")
        note = Gio.Notification.new(_("New mail · %s") % account.display_name)
        note.set_body(f"{sender}: {subject}")
        note.set_icon(self._type_icon("mail-unread-symbolic"))
        note.set_priority(Gio.NotificationPriority.HIGH if tier == 1
                          else Gio.NotificationPriority.NORMAL)
        payload = GLib.Variant("s", f"{account.id}\x1f{msg.get('id', '')}")
        note.set_default_action(
            Gio.Action.print_detailed_name("app.notify-open-mail", payload))
        self._app.send_notification(f"mail-{account.id}-{msg.get('id', '')}", note)

    def _poll_calendar(self, account) -> None:
        now = datetime.now(timezone.utc)
        start_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def work():
            from ..widgets.clients import build_account_client

            client = build_account_client(self._app, account)
            return client.list_events(start_iso, end_iso)

        self._spawn(f"cal:{account.id}", work,
                    lambda r, e: self._on_calendar(account, r, e))

    def _on_calendar(self, account, events, error) -> bool:
        # Only an ERROR skips the baseline: an empty next hour is a valid
        # baseline too (returning early on it left the account unprimed, so
        # the first event hours later was swallowed as "baseline").
        if error or events is None:
            return False
        now = datetime.now(timezone.utc)
        # An event newly inside the next-hour window → tell an open calendar /
        # Activity feed to refresh, so it appears (and can go "Live now") without
        # a manual reload. The first poll only learns the baseline.
        seen = self._seen_events.setdefault(account.id, set())
        ids = {ev.get("id") for ev in events}
        first_time = f"cal:{account.id}" not in self._primed
        new_ids = ids - seen
        seen.update(ids)
        self._trim_set(seen, self._MAX_SEEN_EVENTS, keep=ids)
        if first_time:
            self._primed.add(f"cal:{account.id}")
        elif new_ids:
            self._invalidate(f"{account.id}:events:")
            win = self._main_window()
            if win is not None:
                if hasattr(win, "refresh_account_calendar"):
                    win.refresh_account_calendar(account.id)
                if hasattr(win, "refresh_account_activity"):
                    win.refresh_account_activity(account.id)
            # Keep the GNOME Shell / Evolution calendar mirror in sync even when
            # the Cloudy window is closed or on another tab.
            try:
                from ..core.eds_publish import publish_account_current_month_async

                publish_account_current_month_async(self._app, account)
            except Exception:  # noqa: BLE001 - notifications must not break on EDS
                pass
        for ev in events:
            if ev.get("all_day"):
                continue
            key = f"{account.id}:{ev.get('id')}"
            if key in self._notified_events:
                continue
            start = _parse_dt(ev.get("start", ""))
            if start is None:
                continue
            delta = start - now
            if timedelta(0) <= delta <= _REMINDER_WINDOW:
                # Meeting reminders are time-critical (tier 1). Mark notified even
                # when suppressed (DND/quiet) — firing a stale reminder late is
                # worse than skipping it.
                if self._allowed(1):
                    self._notify_event(account, ev, start)
                self._notified_events.add(key)
        # Never evict a reminder for an event still in the window, or it fires
        # again on the next poll.
        self._trim_set(self._notified_events, self._MAX_NOTIFIED_EVENTS,
                       keep={f"{account.id}:{ev.get('id')}" for ev in events})
        return False

    def _notify_event(self, account, ev, start) -> None:
        subject = ev.get("subject", "") or _("(no title)")
        when = start.astimezone().strftime("%H:%M")
        join_url = ev.get("online_url", "")
        note = Gio.Notification.new(
            _("Meeting starting") if join_url else _("Upcoming event"))
        note.set_body(_("%(title)s at %(time)s") % {"title": subject, "time": when})
        note.set_icon(self._type_icon("x-office-calendar-symbolic"))
        # An online meeting reads like an incoming call: urgent (resident) banner,
        # a one-tap Join that opens the meeting in the browser, and a ring cue.
        # Clicking the body still opens the event; ignoring/closing it = decline.
        note.set_priority(Gio.NotificationPriority.URGENT if join_url
                          else Gio.NotificationPriority.HIGH)
        payload = GLib.Variant("s", f"{account.id}\x1f{ev.get('id', '')}")
        note.set_default_action(
            Gio.Action.print_detailed_name("app.notify-open-calendar", payload))
        if join_url:
            note.add_button(_("Join"), Gio.Action.print_detailed_name(
                "app.notify-join-meeting", GLib.Variant("s", join_url)))
            self._play_ring()
        self._app.send_notification(f"event-{account.id}-{ev.get('id', '')}", note)

    # -- pending meeting invitations --------------------------------------
    def _poll_invites(self, account) -> None:
        """Sweep the next two weeks for events the user hasn't answered
        (responseStatus notResponded / needsAction). Providers can't filter on
        the response server-side (verified Graph limitation), so this lists the
        window and counts client-side — which is why it runs on its own slower
        cadence than the next-hour reminder poll."""
        now_mono = time.monotonic()
        if now_mono - self._invite_polled.get(account.id, 0.0) < _INVITE_POLL_SECONDS:
            return
        self._invite_polled[account.id] = now_mono
        now = datetime.now(timezone.utc)
        start_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = (now + _INVITE_WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")

        def work():
            from ..widgets.clients import build_account_client

            client = build_account_client(self._app, account)
            return client.list_events(start_iso, end_iso)

        self._spawn(f"invites:{account.id}", work,
                    lambda r, e: self._on_invites(account, r, e))

    def _on_invites(self, account, events, error) -> bool:
        if error or events is None:
            return False
        pending = [ev for ev in events
                   if (ev.get("response") or "").lower()
                   in ("notresponded", "needsaction")]
        self._pending_invites[account.id] = len(pending)
        win = self._main_window()
        if win is not None and hasattr(win, "set_account_pending_invites"):
            win.set_account_pending_invites(account.id, len(pending))
        # Banner once per invite; the first sweep is baseline-only so a fresh
        # start doesn't re-announce every long-standing unanswered invite.
        seen = self._seen_invites.setdefault(account.id, set())
        first_time = f"invites:{account.id}" not in self._primed
        self._primed.add(f"invites:{account.id}")
        for ev in pending:
            eid = ev.get("id")
            if not eid or eid in seen:
                continue
            seen.add(eid)
            if not first_time and self._allowed(1):
                self._notify_invite(account, ev)
        self._trim_set(seen, self._MAX_SEEN_EVENTS,
                       keep={ev.get("id") for ev in pending})
        return False

    def refresh_invites(self, account_id: str) -> None:
        """Re-run the pending-invite sweep for one account soon.

        Called after the user answers an invite (e.g. from the event window)
        so the Calendar tab badge and banner state catch up immediately,
        instead of waiting out the slow invite cadence. One-shot, best-effort;
        unknown/signed-out accounts are ignored."""
        for account in self._app.registry.accounts():
            if account.id == account_id:
                break
        else:
            return
        if not account.signed_in:
            return
        # Drop the per-account throttle so the sweep actually runs, and let
        # _spawn's busy-key collapse it into any sweep already in flight.
        self._invite_polled.pop(account_id, None)
        GLib.timeout_add_seconds(2, self._poll_invites, account)

    def _notify_invite(self, account, ev) -> None:
        subject = ev.get("subject", "") or _("(no title)")
        start = _parse_dt(ev.get("start", ""))
        when = start.astimezone().strftime("%a %d %b, %H:%M") if start else ""
        note = Gio.Notification.new(_("You're invited · %s") % account.display_name)
        note.set_body(_("%(title)s — %(time)s") % {"title": subject, "time": when}
                      if when else subject)
        note.set_icon(self._type_icon("x-office-calendar-symbolic"))
        note.set_priority(Gio.NotificationPriority.HIGH)
        payload = GLib.Variant("s", f"{account.id}\x1f{ev.get('id', '')}")
        note.set_default_action(
            Gio.Action.print_detailed_name("app.notify-open-calendar", payload))
        self._app.send_notification(f"invite-{account.id}-{ev.get('id', '')}", note)

    def _play_ring(self) -> None:
        """Best-effort 'incoming call' cue for a starting online meeting. Plays
        the freedesktop ``phone-incoming-call`` theme sound via GSound when it's
        available; a missing GSound (e.g. a minimal runtime) just means silence."""
        if not hasattr(self, "_gsound"):
            self._gsound = None
            from .gi_compat import require
            if require("GSound", ("1.0",)) is not None:
                try:
                    from gi.repository import GSound
                    ctx = GSound.Context()
                    ctx.init(None)
                    self._gsound = ctx
                except Exception:  # noqa: BLE001 - sound is non-essential
                    self._gsound = None
        if self._gsound is None:
            return
        try:
            self._gsound.play_simple({"event.id": "phone-incoming-call"}, None)
        except Exception:  # noqa: BLE001 - never let a sound hiccup break polling
            pass

    # -- chat (Teams / Google Chat) --------------------------------------
    def _poll_chat(self, account) -> None:
        first_time = f"chat:{account.id}" not in self._primed

        def work():
            from ..widgets.clients import build_account_client

            client = build_account_client(self._app, account)
            return client.list_chats()

        self._spawn(f"chat:{account.id}", work,
                    lambda r, e: self._on_chat(account, first_time, r, e))

    def _on_chat(self, account, first_time, chats, error) -> bool:
        if error or not chats:
            return False
        seen = self._seen_chat.setdefault(account.id, {})
        if first_time:  # baseline only: learn current chats without notifying
            for c in chats:
                seen[c["id"]] = c.get("last_at", "")
            self._trim_chat_seen(seen, self._MAX_SEEN_CHAT)
            self._primed.add(f"chat:{account.id}")
            self._poll_reactions(account, chats)
            return False
        self._poll_reactions(account, chats)
        unread = self._chat_unread.setdefault(account.id, set())
        muted = self._muted_ids(account, "chat")
        badge_changed = False
        any_changed = False
        to_notify = []
        for c in chats:
            last = c.get("last_at", "")
            changed = bool(last) and last != seen.get(c["id"])
            seen[c["id"]] = last
            any_changed = any_changed or changed
            # Only notify/badge for messages from SOMEONE ELSE — your own just-sent
            # message also moves the chat's timestamp, but shouldn't ping you.
            if not (changed and not c.get("from_me")):
                continue
            if c["id"] in muted:
                continue  # silenced: no badge, no banner
            if self._open_chat == (account.id, c["id"]):
                win = self._main_window()
                if win is not None and win.is_active():
                    continue  # the user is reading this chat right now
            unread.add(c["id"])  # light up the red badge (always, even in DND)
            badge_changed = True
            # 1:1 chats are direct (tier 1); group/meeting chatter is ambient (2).
            tier = 1 if c.get("kind") == "oneOnOne" else 2
            if self._allowed(tier):
                to_notify.append((c, tier))
            elif tier > 1 and self._digest_active():
                self._enqueue_chat(account, c)
        self._trim_chat_seen(seen, self._MAX_SEEN_CHAT)
        if badge_changed:
            self._push_chat_badge(account.id)
        # Live-update the open chat list (reorder + unread marks) on any change,
        # including your own just-sent message bumping a conversation up — the
        # same liveness the Mail list gets.
        if any_changed:
            win = self._main_window()
            if win is not None:
                if hasattr(win, "refresh_account_chat"):
                    win.refresh_account_chat(account.id)
                if hasattr(win, "refresh_account_activity"):
                    win.refresh_account_activity(account.id)
        for chat, tier in to_notify[:_MAX_MAIL_PER_TICK]:
            self._notify_chat(account, chat, tier)
        return False

    def _notify_chat(self, account, chat, tier: int = 2) -> None:
        name = chat.get("name", "") or _("Chat")
        preview = (chat.get("preview", "") or "").strip() or _("New message")
        note = Gio.Notification.new(_("New message · %s") % account.display_name)
        note.set_body(f"{name}: {preview}")
        note.set_icon(self._type_icon("user-available-symbolic"))
        note.set_priority(Gio.NotificationPriority.HIGH if tier == 1
                          else Gio.NotificationPriority.NORMAL)
        payload = GLib.Variant("s", f"{account.id}\x1f{chat['id']}")
        note.set_default_action(
            Gio.Action.print_detailed_name("app.notify-open-chat", payload))
        self._app.send_notification(f"chat-{account.id}-{chat['id']}", note)

    # -- reactions to my chat messages (Teams) ---------------------------
    def _poll_reactions(self, account, chats) -> None:
        """Sweep the most recently active chats for messages modified since
        each chat's watermark and announce new reactions on my messages. The
        first sweep of a chat is a silent baseline. Teams work/school only."""
        if (account.provider != "microsoft" or account.is_personal
                or account.id in self._reaction_off):
            return
        now_mono = time.monotonic()
        if now_mono - self._reaction_polled.get(account.id, -1e9) < _REACTION_POLL_SECONDS:
            return
        self._reaction_polled[account.id] = now_mono
        recent = sorted((c for c in chats if c.get("id")),
                        key=lambda c: c.get("last_at", "") or "",
                        reverse=True)[:_REACTION_MAX_CHATS]
        if not recent:
            return
        marks = self._reaction_marks.setdefault(account.id, {})
        baseline = (datetime.now(timezone.utc) - _REACTION_BASELINE).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z")
        jobs = [(c, marks.get(c["id"]) or baseline, c["id"] not in marks)
                for c in recent]

        def work():
            from ..widgets.clients import build_account_client

            client = build_account_client(self._app, account)
            fetch = getattr(client, "chat_messages_modified_since", None)
            if fetch is None:
                return {"unsupported": True}
            out = {}
            for chat, since, _first in jobs:
                try:
                    out[chat["id"]] = fetch(chat["id"], since)
                except Exception as exc:  # noqa: BLE001 - per-chat, keep sweeping
                    if str(exc).startswith("Graph 400"):
                        return {"unsupported": True}
                    out[chat["id"]] = None
            return out

        self._spawn(f"react:{account.id}", work,
                    lambda r, e: self._on_reactions(account, jobs, r, e))

    def _on_reactions(self, account, jobs, result, error) -> bool:
        if error or not result:
            return False
        if result.get("unsupported"):
            self._reaction_off.add(account.id)  # filter rejected: stay quiet
            return False
        marks = self._reaction_marks.setdefault(account.id, {})
        seen = self._reaction_seen.setdefault(account.id, set())
        muted = self._muted_ids(account, "chat")
        to_notify = []
        for chat, since, first in jobs:
            got = result.get(chat["id"])
            if got is None:
                continue  # transient failure: keep the old watermark, retry later
            rows, newest = got
            if newest and _stamp_newer(newest, marks.get(chat["id"]) or since):
                marks[chat["id"]] = newest
            else:
                marks.setdefault(chat["id"], since)
            fresh = new_reactions_on_mine(rows, since, seen)
            if first or chat["id"] in muted:
                continue  # baseline / muted: remember, never announce
            if self._open_chat == (account.id, chat["id"]):
                win = self._main_window()
                if win is not None and win.is_active():
                    continue  # the user is looking at it
            for row, emoji, who in fresh:
                to_notify.append((chat, row, emoji, who))
        if len(seen) > 4000:  # bound a long-running session
            seen.clear()
        if not to_notify or not self._allowed(2):
            return False
        for chat, row, emoji, who in to_notify[:_MAX_MAIL_PER_TICK]:
            self._notify_reaction(account, chat, row, emoji, who)
        return False

    def _notify_reaction(self, account, chat, row, emoji, who) -> None:
        name = who.get("name") or _("Someone")
        snippet = " ".join((row.get("text", "") or "").split())
        if len(snippet) > 80:
            snippet = snippet[:79] + "…"
        title = chat.get("name", "") or _("Chat")
        note = Gio.Notification.new(title)
        if snippet:
            body = _("%(name)s reacted %(emoji)s to your message: %(text)s") % {
                "name": name, "emoji": emoji, "text": snippet}
        else:
            body = _("%(name)s reacted %(emoji)s to your message") % {
                "name": name, "emoji": emoji}
        note.set_body(body)
        note.set_icon(self._type_icon("user-available-symbolic"))
        note.set_priority(Gio.NotificationPriority.NORMAL)
        payload = GLib.Variant("s", f"{account.id}\x1f{chat['id']}")
        note.set_default_action(
            Gio.Action.print_detailed_name("app.notify-open-chat", payload))
        self._app.send_notification(
            f"react-{account.id}-{chat['id']}-{row.get('id', '')}", note)

    # -- starred channels (Teams) ----------------------------------------
    # Watermarks ("the newest post the user has seen") live in a notifier-side
    # dict rather than inside the pin entries: the registry's only update path
    # (registry.update) emits "changed", which rebuilds the whole sidebar —
    # far too heavy to fire on every new channel post. The dict is persisted
    # through the app cache instead. The key deliberately leads with
    # "channel-seen" (not "{account}:channel-seen"): Teams reloads and account
    # refreshes invalidate cache keys by the bare account-id prefix, which
    # would wipe the watermarks and force a full re-baseline.
    def _channel_watermarks(self, account_id: str) -> dict:
        """The account's {channel id: newest seen stamp}, seeded from the
        persisted cache on first use (the in-memory dict is authoritative
        for the rest of the session)."""
        marks = self._channel_seen.get(account_id)
        if marks is None:
            marks = {}
            cache = getattr(self._app, "cache", None)
            if cache is not None:
                stored = cache.get(f"channel-seen:{account_id}")
                if stored is not None and isinstance(stored[0], dict):
                    marks = dict(stored[0])
            self._channel_seen[account_id] = marks
        return marks

    def _save_channel_seen(self, account_id: str, marks: dict) -> None:
        cache = getattr(self._app, "cache", None)
        if cache is not None:
            cache.set(f"channel-seen:{account_id}", dict(marks))

    def _poll_channels(self, account) -> None:
        now_mono = time.monotonic()
        if now_mono - self._channel_polled.get(account.id, 0.0) < _CHANNEL_POLL_SECONDS:
            return
        self._channel_polled[account.id] = now_mono
        pins = [p for p in (account.pinned_sources or [])
                if p.get("kind") == "channel" and p.get("id")]
        if not pins:
            return

        def work():
            from ..widgets.clients import build_account_client

            client = build_account_client(self._app, account)
            pages = []
            for p in pins:  # bounded: exactly one newest-page call per channel
                try:
                    posts, _next = client.list_channel_messages_page(
                        p.get("team_id", ""), p["id"], limit=5)
                except Exception:  # noqa: BLE001 - one dead/inaccessible channel
                    continue       # must not sink the rest of the sweep
                pages.append((p, posts))
            return pages

        self._spawn(f"channels:{account.id}", work,
                    lambda r, e: self._on_channels(account, r, e))

    def _on_channels(self, account, pages, error) -> bool:
        if error or pages is None:
            return False
        marks = self._channel_watermarks(account.id)
        unread = self._channel_unread.setdefault(account.id, set())
        muted = self._muted_ids(account, "channel")
        starred = set()
        badge_changed = False
        any_new = False
        to_notify = []
        for pin, posts in pages:
            cid = pin.get("id", "")
            starred.add(cid)
            tip = _newest_post(posts)
            sent = tip.get("sent", "") if tip is not None else ""
            if not cid or not sent:
                continue
            if cid not in marks:  # first sight (app start / newly starred):
                marks[cid] = sent  # baseline only — learn, don't announce
                any_new = True
                continue
            if not _stamp_newer(sent, marks[cid]):
                continue  # nothing newer than the watermark
            marks[cid] = sent  # advance the watermark (always, muted or not)
            any_new = True
            if tip.get("is_mine"):
                continue  # your own just-sent post: no ping
            if cid in muted:
                continue  # silenced: no badge, no banner
            unread.add(cid)  # light up the badge (always, even in DND)
            badge_changed = True
            # Channel chatter is ambient (tier 2) — batched at 'digest'.
            if self._allowed(2):
                to_notify.append((pin, tip))
            elif self._digest_active():
                self._enqueue_channel(account, pin)
        # Drop flags for channels unstarred mid-cycle so the count can't drift.
        if not starred.issuperset(unread):
            unread.intersection_update(starred)
            badge_changed = True
        if any_new:
            self._save_channel_seen(account.id, marks)
            # The Dashboard folds channel rows into its aggregate; drop the
            # cached copy so it refetches with the new watermark gating.
            cache = getattr(self._app, "cache", None)
            if cache is not None:
                cache.invalidate(prefix="dashboard:")
            win = self._main_window()
            if win is not None and hasattr(win, "refresh_account_activity"):
                win.refresh_account_activity(account.id)
        if badge_changed:
            self._push_channel_badge(account.id)
        for pin, tip in to_notify[:_MAX_MAIL_PER_TICK]:
            self._notify_channel(account, pin, tip)
        return False

    def _notify_channel(self, account, pin, tip) -> None:
        channel = pin.get("name", "") or _("Channel")
        team = pin.get("team_name", "") or _("Teams")
        sender = (tip.get("from", "") or "").strip()
        snippet = (tip.get("subject") or tip.get("text") or "").strip()
        body = (f"{sender}: {snippet}" if sender and snippet
                else sender or snippet or _("New post"))
        note = Gio.Notification.new(_("New post in #%s · %s") % (channel, team))
        note.set_body(body)
        note.set_icon(self._type_icon("system-users-symbolic"))
        note.set_priority(Gio.NotificationPriority.NORMAL)
        payload = GLib.Variant("s", f"{account.id}\x1f{pin.get('id', '')}")
        note.set_default_action(
            Gio.Action.print_detailed_name("app.notify-open-teams", payload))
        self._app.send_notification(f"channel-{account.id}-{pin.get('id', '')}", note)

    @staticmethod
    def _trim_set(s: set, max_size: int, keep=()) -> None:
        """Bound a dedup set to ``max_size`` items.

        Sets don't remember insertion order, so eviction is arbitrary — which
        is only safe for ids the server no longer returns. ``keep`` (the ids in
        the poll just processed) is never evicted: dropping one of those would
        make the very next poll treat it as new and notify it again."""
        excess = len(s) - max_size
        if excess <= 0:
            return
        keep = set(keep)
        evictable = sorted((x for x in s if x not in keep), key=str)
        s.difference_update(evictable[:excess])

    @staticmethod
    def _trim_chat_seen(seen: dict, max_size: int) -> None:
        """Keep only the most recently touched chats in the seen map."""
        if len(seen) <= max_size:
            return
        # Sort by last_at value (newest first) and drop the oldest entries.
        items = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)
        seen.clear()
        seen.update(items[:max_size])

    # -- thread plumbing --------------------------------------------------
    @staticmethod
    def _run(work, on_done) -> None:
        try:
            result = work()
            GLib.idle_add(on_done, result, None)
        except Exception as exc:  # noqa: BLE001 - surfaced as an error arg
            GLib.idle_add(on_done, None, str(exc))
