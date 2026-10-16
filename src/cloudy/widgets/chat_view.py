# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Chat surface: a two-pane messenger for Teams chats / Google Chat spaces.

Left pane = the list of chats (most-recent first). Right pane = the selected
chat's message thread (bubbles) with a composer pinned to the bottom. Both the
chat list and each thread are cached (stale-while-revalidate) like Mail.

Provider notes: Teams chats need a work/school account (``Chat.ReadWrite``).
Google Chat is Workspace-only — on a consumer Gmail account the API call fails
and the view shows an "unavailable" placeholder rather than an empty list.
"""

from __future__ import annotations

import html
import re
import time
import urllib.parse
from datetime import datetime, timezone
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gtk, Pango

from .chat_avatar import (
    OWN_STATUSES,
    build_avatar,
    own_avatar,
    presence_dot,
    presence_label,
    refresh_presence,
    set_avatar_presence,
)
from .format import esc, parse_iso_utc, relative_time
from .imaging import shrink_image_bytes, texture_from_png_bytes, thumbnail_texture
from .source_nav import (
    SCOPE_HINT,
    action_row,
    clear_listbox,
    friendly_error,
    is_muted,
    is_pinned,
    is_scope_error,
    local_initial_folder,
    message_row,
    patch_listbox,
    run_async,
    status_page,
    toggle_mute,
    toggle_pin,
)

# Markdown detection for the composer's rich-send path. The lookarounds keep
# the markers word/space-bounded so snake_case identifiers and underscored URLs
# aren't mistaken for italic — a false positive forced an HTML send, which
# Google Chat rejects outright.
_MD_BOLD = re.compile(r"(?<!\S)\*\*(.+?)\*\*(?!\S)", re.DOTALL)
_MD_ITALIC = re.compile(r"(?<!\w)_(.+?)_(?!\w)", re.DOTALL)


def _merge_chat_pages(existing: list, fresh: list) -> list:
    """Merge a freshly-fetched chats page into the loaded list by id.

    A background refresh only holds page 1, so replacing the list wholesale
    would drop every older conversation already paged in. The fresh copy wins
    for chats it covers (new preview/unread state), entries it doesn't cover
    are kept, and the result sorts newest-first."""
    by_id = {c.get("id"): c for c in existing if c.get("id")}
    for c in fresh:
        if c.get("id"):
            by_id[c["id"]] = c
    return sorted(by_id.values(), key=lambda c: c.get("last_at", ""), reverse=True)


class ChatView(Adw.Bin):
    __gtype_name__ = "CloudyChatView"

    def __init__(self, window, account):
        super().__init__()
        self._window = window
        self._account = account
        self._all_chats: list[dict] = []  # full list (unfiltered)
        self._query = ""
        self._chat_id = None
        self._chat_name = ""
        self._rows_by_id: dict = {}
        self._msg_next_token = None   # cursor for older messages in the open chat
        self._msg_loading = False
        self._older_row = None        # the "Load older" widget atop the thread
        self._chats_next_token = None  # cursor for older conversations
        self._chats_loading = False
        self._chats_more_row = None
        # chat id -> last_at watermark at read time. A watermark, not a flag: a
        # message newer than it must re-bold the row (a permanent "read" mark
        # made the row and the red badge disagree forever after one open).
        self._read_ids: dict = {}
        self._failed_bubbles: list = []  # (chat id, widget) of un-sent messages
        self._editing = None           # message being edited, if any
        self._chat_members: list = []  # current chat's members (for @mentions)
        self._mentions: list = []      # mentions picked for the pending message
        self._mention_pop = None       # the @-autocomplete popover
        self._search_mode = False      # showing server message-search results
        self._search_timer = None      # debounce for search-as-you-type
        self._bubble_widgets: dict = {}  # message id -> its bubble widget (in-place updates)
        # url -> (texture, original bytes) for already-fetched inline images, so a
        # full thread rebuild (e.g. reconciling an optimistic send) reuses decoded
        # images instantly instead of re-downloading them all.
        self._image_cache: dict = {}
        self._file_info: dict = {}     # reference-file url -> {name, size, web_url}
        self._presence: dict = {}      # user_id -> {availability, activity}
        self._presence_source = None   # periodic presence-refresh timer
        self._poll_source = None       # adaptive open-thread poll timer
        self._poll_inflight = None     # chat id of the tick-driven fetch in flight
        self._thread_sig = None        # signature of the rendered thread (poll diff)
        self._members_pop = None       # the group roster/management popover
        self._star_chat_name = ""      # title the star button pins the chat under
        # Modified-since poll (live reactions/edits/deletes on messages older
        # than the newest page): chat id -> lastModifiedDateTime watermark.
        self._mod_marks: dict = {}
        self._mod_inflight = None      # chat id of the modified-since fetch in flight
        self._mod_polled_at = 0.0      # monotonic time of the last one
        self._mod_unsupported = False  # tenant rejected the filter: page-only polling
        self._my_presence = ""         # the signed-in user's own availability

        # Tell the notifier which chat is actually on screen — it skips badging
        # the conversation being read. Cleared while the tab is hidden (an
        # Adw.ViewStack unmaps the hidden page) so background arrivals badge.
        self.connect("map", lambda *_a: self._on_mapped())
        self.connect("unmap", lambda *_a: self._set_notifier_open_chat(None))

        # -- left pane: the chat list ------------------------------------
        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE,
                                  valign=Gtk.Align.START)
        self._list.add_css_class("navigation-sidebar")
        self._list.connect("row-activated", self._on_chat_activated)
        list_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         vexpand=True)
        list_scroll.set_child(self._list)
        # Auto-load older conversations when the list is scrolled near the end.
        list_scroll.get_vadjustment().connect("value-changed", self._on_list_scrolled)

        self._search = Gtk.SearchEntry(
            placeholder_text=_("Search chats and messages…"),
            hexpand=True)
        self._search.connect("search-changed", self._on_search_changed)
        self._search.connect("activate", self._on_search_activate)  # message search
        search_bar = Gtk.Box(margin_top=6, margin_bottom=6,
                             margin_start=10, margin_end=10)
        search_bar.append(self._search)

        new_btn = Gtk.Button(icon_name="chat-message-new-symbolic",
                             tooltip_text=_("New Chat…"))
        new_btn.connect("clicked", self._on_new_chat)

        sidebar_tb = Adw.ToolbarView()
        header = Adw.HeaderBar(
            show_start_title_buttons=False, show_end_title_buttons=False,
            show_back_button=False,
            title_widget=Adw.WindowTitle(title=_("Chats")))
        header.pack_start(new_btn)
        # Your own presence: avatar + dot, a menu to set a manual status
        # (Teams work/school accounts only — nothing to publish elsewhere).
        self._me_btn = None
        if account.provider == "microsoft" and not account.is_personal:
            self._me_btn = self._build_status_button()
            header.pack_end(self._me_btn)
        sidebar_tb.add_top_bar(header)
        sidebar_tb.add_top_bar(search_bar)
        sidebar_tb.set_content(list_scroll)
        sidebar_page = Adw.NavigationPage(title=_("Chat"), tag="chats")
        sidebar_page.set_child(sidebar_tb)

        # -- right pane: the thread + composer ---------------------------
        self._thread = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                               margin_top=12, margin_bottom=12,
                               margin_start=12, margin_end=12, valign=Gtk.Align.END,
                               vexpand=True)
        self._thread_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self._thread_scroll.set_child(self._thread)
        # Stick to the bottom: re-pin on every size change (bubbles/images
        # allocate *after* render, so a one-shot scroll lands mid-thread). The
        # pinned/scrolled-up state is derived purely from the adjustment's
        # value, so it stays correct no matter how the user scrolls — wheel,
        # trackpad, scrollbar drag, PageUp/Down or Home/End all route through
        # the same "value-changed" handler.
        self._autoscroll = True
        self._anchor_bottom = None  # distance-from-bottom to preserve on prepend
        self._pending_scroll_mid = None  # message to land on after a forward jump
        self._forward_return_to = None   # chat to bounce back to if a jump 403s
        self._deleted_ids = set()   # locally-deleted msgs to hide until server catches up
        self._adjusting = False     # guard: ignore our own programmatic scrolls
        self._scroll_anim = None    # active "jump to latest" animation, if any
        self._rendered_sigs = []    # per-message fingerprints of the live thread
        # The un-acked optimistic echo, if one is showing: {"chat_id", "widget",
        # "text", "confirmed_id"}. When the server confirms it, that exact
        # widget is adopted in place (status flips Sending→Sent) instead of
        # rebuilding the whole thread — so its decoded image never reloads and
        # the view never jumps. confirmed_id is the created message's id once
        # the POST returns, so adoption matches by id (rich sends never match
        # by text) and never against a different chat's thread.
        self._optimistic = None
        self._hold_tick = None      # frame-clock callback holding scroll position
        self._hold_until = 0        # frame time (µs) the hold expires
        # Scrolled up and content grew BELOW the viewport top (a new message
        # appended, an image in a newer bubble decoding): hold this exact
        # value instead of the distance-from-bottom, which would scroll the
        # text being read up by the new content's height.
        self._pin_value = None
        self._unseen = 0            # messages that arrived while scrolled up
        vadj = self._thread_scroll.get_vadjustment()
        vadj.connect("changed", self._on_thread_resized)        # height changed
        vadj.connect("value-changed", self._on_thread_scrolled)  # any scroll
        # Floating "jump to newest" button, shown only when scrolled up. When
        # messages arrive while the user reads history it grows into a
        # "N new messages" pill instead of yanking the view down.
        self._to_bottom_btn = Gtk.Button(
            tooltip_text=_("Go to latest"),
            halign=Gtk.Align.END, valign=Gtk.Align.END,
            margin_end=14, margin_bottom=14, visible=False)
        to_bottom_box = Gtk.Box(spacing=6)
        to_bottom_box.append(Gtk.Image.new_from_icon_name("go-bottom-symbolic"))
        self._unseen_lbl = Gtk.Label(visible=False)
        to_bottom_box.append(self._unseen_lbl)
        self._to_bottom_btn.set_child(to_bottom_box)
        self._to_bottom_btn.add_css_class("circular")
        self._to_bottom_btn.add_css_class("osd")
        self._to_bottom_btn.connect("clicked",
                                    lambda *_a: self._scroll_to_bottom(animate=True))
        self._thread_overlay = Gtk.Overlay()
        self._thread_overlay.set_child(self._thread_scroll)
        self._thread_overlay.add_overlay(self._to_bottom_btn)

        self._reader = Adw.Bin(vexpand=True)
        self._reader.set_child(status_page(
            "user-available-symbolic", _("No chat selected"),
            _("Pick a conversation from the list to read it here.")))

        self._entry = Gtk.Entry(
            hexpand=True, placeholder_text=_("Write a message…"), sensitive=False)
        self._entry.connect("activate", self._on_send)
        self._entry.connect("changed", self._on_entry_changed)  # @-mention picker
        # Ctrl+V of a clipboard image → send it as an attachment (capture phase
        # so we intercept before the entry's own text paste).
        paste = Gtk.EventControllerKey()
        paste.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        paste.connect("key-pressed", self._on_entry_key)
        self._entry.add_controller(paste)
        self._attach_btn = Gtk.Button(
            icon_name="mail-attachment-symbolic",
            tooltip_text=_("Attach files (or drop / paste them here)"),
            sensitive=False)
        self._attach_btn.add_css_class("flat")
        self._attach_btn.connect("clicked", self._on_attach)

        # Formatting + emoji: bold/italic wrap the selection in markdown that the
        # send path converts to HTML; the emoji button opens an insert picker.
        self._emoji_btn = Gtk.Button(
            icon_name="face-smile-symbolic", tooltip_text=_("Emoji"),
            sensitive=False)
        self._emoji_btn.add_css_class("flat")
        self._emoji_btn.connect("clicked", self._on_emoji_picker)
        self._bold_btn = Gtk.Button(
            icon_name="format-text-bold-symbolic", tooltip_text=_("Bold"),
            sensitive=False)
        self._bold_btn.add_css_class("flat")
        self._bold_btn.connect("clicked", lambda *_a: self._wrap_selection("**"))
        self._italic_btn = Gtk.Button(
            icon_name="format-text-italic-symbolic", tooltip_text=_("Italic"),
            sensitive=False)
        self._italic_btn.add_css_class("flat")
        self._italic_btn.connect("clicked", lambda *_a: self._wrap_selection("_"))

        # Reply context bar (shown when replying to a message) and a staged
        # image strip (pasted screenshots wait here until you hit Send).
        self._pending: list = []  # [{data, ctype, widget}]
        self._reply_to = None
        self._reply_bar = Gtk.Box(spacing=8, margin_start=10, margin_end=10,
                                  margin_top=4, visible=False)
        self._reply_lbl = Gtk.Label(xalign=0, hexpand=True,
                                    ellipsize=Pango.EllipsizeMode.END)
        self._reply_lbl.add_css_class("caption")
        self._reply_bar.append(Gtk.Image.new_from_icon_name("mail-reply-sender-symbolic"))
        self._reply_bar.append(self._reply_lbl)
        cancel_reply = Gtk.Button(icon_name="window-close-symbolic",
                                  tooltip_text=_("Cancel Reply"))
        cancel_reply.add_css_class("flat")
        cancel_reply.connect("clicked", lambda *_a: self._on_cancel_ctx())
        self._reply_bar.append(cancel_reply)

        self._preview = Gtk.Box(spacing=6, margin_start=10, margin_end=10,
                               margin_top=4, visible=False)

        entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                            margin_top=6, margin_bottom=6, margin_start=10, margin_end=10)
        entry_row.append(self._attach_btn)
        entry_row.append(self._emoji_btn)
        entry_row.append(self._bold_btn)
        entry_row.append(self._italic_btn)
        entry_row.append(self._entry)  # Enter sends (no separate send button)

        # Multi-select action bar (revealed in select mode), above the composer.
        self._select_mode = False
        self._selected_msgs: dict = {}  # message id -> msg
        self._select_bar = self._build_select_bar()

        composer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        composer.append(self._select_bar)
        composer.append(self._reply_bar)
        composer.append(self._preview)
        composer.append(entry_row)

        content_tb = Adw.ToolbarView()
        self._content_header = Adw.HeaderBar(
            show_start_title_buttons=False, show_end_title_buttons=False)
        # Title = chat name with a presence dot (1:1) / member count (group),
        # mirroring the Teams conversation header.
        self._header_title = Adw.WindowTitle(title=_("Conversation"), subtitle="")
        self._content_header.set_title_widget(self._header_title)
        self._members_btn = Gtk.Button(icon_name="system-users-symbolic",
                                       tooltip_text=_("People in this chat"),
                                       visible=False)
        self._members_btn.connect("clicked", self._on_show_members)
        self._content_header.pack_end(self._members_btn)
        # Star the open chat → it's pinned to the top of the Dashboard's chats.
        self._star_btn = Gtk.Button(icon_name="non-starred-symbolic",
                                    tooltip_text=_("Star this chat for the Dashboard"),
                                    visible=False)
        self._star_btn.add_css_class("flat")
        self._star_btn.connect("clicked", self._on_star_clicked)
        self._content_header.pack_end(self._star_btn)
        # Mute the open chat → no notification banner or badge for it.
        self._mute_btn = Gtk.Button(icon_name="preferences-system-notifications-symbolic",
                                    tooltip_text=_("Mute notifications for this chat"),
                                    visible=False)
        self._mute_btn.add_css_class("flat")
        self._mute_btn.connect("clicked", self._on_mute_clicked)
        self._content_header.pack_end(self._mute_btn)
        # Conversation actions (Join meeting / pins / Hide / Leave). Cloudy *is*
        # the chat client, so there's deliberately no "Open in Teams" hop.
        self._more_btn = Gtk.Button(icon_name="view-more-symbolic",
                                    tooltip_text=_("More chat actions"),
                                    visible=False)
        self._more_btn.add_css_class("flat")
        self._more_btn.connect("clicked", self._on_more_clicked)
        self._content_header.pack_end(self._more_btn)
        # Meeting chats get a one-click Join, like Teams' header.
        self._join_btn = Gtk.Button(label=_("Join"), visible=False,
                                    tooltip_text=_("Join the meeting"))
        self._join_btn.add_css_class("suggested-action")
        self._join_btn.connect("clicked", lambda *_a: self._join_meeting())
        self._content_header.pack_start(self._join_btn)
        content_tb.add_top_bar(self._content_header)
        # Pinned-message banner (Teams' pinned bar): newest pin, click jumps.
        self._pins: list = []
        self._pin_bar = self._build_pin_bar()
        content_tb.add_top_bar(self._pin_bar)
        content_tb.set_content(self._reader)
        content_tb.add_bottom_bar(composer)
        content_page = Adw.NavigationPage(title=_("Conversation"), tag="thread")
        content_page.set_child(content_tb)
        # Drop files (any type) or an image anywhere on the conversation to
        # stage them in the composer, like Teams.
        drop = Gtk.DropTarget.new(GObject.TYPE_NONE, Gdk.DragAction.COPY)
        drop.set_gtypes([Gdk.FileList.__gtype__, Gdk.Texture.__gtype__])
        drop.connect("drop", self._on_drop)
        content_tb.add_controller(drop)

        self._split = Adw.NavigationSplitView(
            min_sidebar_width=280, max_sidebar_width=420, sidebar_width_fraction=0.34)
        self._split.set_sidebar(sidebar_page)
        self._split.set_content(content_page)
        self.set_child(self._split)

        self._load_chats()

    # -- helpers ----------------------------------------------------------
    def _cache(self):
        return self._window.get_application().cache

    def _set_list_message(self, text: str) -> None:
        clear_listbox(self._list)
        # clear_listbox just removed the more-row; a stale reference would make
        # the next _render_filtered call remove() a parentless row (GTK critical).
        self._chats_more_row = None
        self._list.append(message_row(text))

    def _reauth_prompt(self) -> None:
        clear_listbox(self._list)
        self._list.append(action_row(
            SCOPE_HINT, _("Re-sign in"),
            lambda: self._window.sign_in_account(self._account)))

    # -- chat list --------------------------------------------------------
    def _on_list_scrolled(self, adj) -> None:
        # Near the bottom of the conversation list → load the next page.
        if (not self._query and self._chats_next_token and not self._chats_loading
                and adj.get_value() >= adj.get_upper() - adj.get_page_size() - 200):
            self._load_more_chats()

    def refresh_live(self) -> None:
        """Re-fetch the chat list so a newly-arrived message bumps its
        conversation to the top (and lights its unread mark) without a manual
        refresh — the notifier calls this when it sees new chat activity, the
        same way the Mail list updates live. The open thread has its own poll."""
        if self.get_root() is None or self._search_mode:
            return
        self._load_chats()

    def _load_chats(self) -> None:
        cached = self._cache().get(f"{self._account.id}:chats")
        if cached is not None:
            self._render_chats(cached[0])  # instant; still revalidate for the cursor
        else:
            self._set_list_message(_("Loading chats…"))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_chats_page()

        run_async(work, self._on_chats)

    def _on_chats(self, result, error) -> bool:
        if error:
            if not self._all_chats:
                if is_scope_error(error):
                    self._reauth_prompt()
                else:
                    self._set_list_message(self._unavailable_text(error))
            return False
        chats, next_token = result
        # A background refresh returns page 1, which carries no older-pages
        # cursor — resetting to None would kill "Load older conversations".
        if next_token is not None:
            self._chats_next_token = next_token
        merged = _merge_chat_pages(self._all_chats, chats)
        self._cache().set(f"{self._account.id}:chats", merged)
        self._render_chats(merged)
        return False

    def _load_more_chats(self) -> None:
        token = self._chats_next_token
        if not token or self._chats_loading:
            return
        self._chats_loading = True
        if self._chats_more_row is not None:
            self._chats_more_row.set_child(self._more_label(_("Loading…")))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_chats_page(page_token=token)

        run_async(work, self._on_more_chats)

    def _on_more_chats(self, result, error) -> bool:
        self._chats_loading = False
        if error:
            self._window.add_toast(_("Couldn't load more: %s") % friendly_error(error))
            self._render_filtered()
            return False
        chats, next_token = result
        self._chats_next_token = next_token
        merged = _merge_chat_pages(self._all_chats, chats)
        self._cache().set(f"{self._account.id}:chats", merged)
        self._render_chats(merged)
        return False

    def _unavailable_text(self, error: str) -> str:
        if self._account.provider == "google":
            return _("Google Chat needs a Workspace account.\n\n%s") % friendly_error(error)
        return _("Couldn't load chats: %s") % friendly_error(error)

    def _on_search_changed(self, entry) -> None:
        # Typing filters the loaded chats by name instantly AND kicks off a
        # debounced server-side message search, so results include messages from
        # chats that aren't loaded (we never hold them all at once).
        raw = entry.get_text().strip()
        self._query = raw.lower()
        if self._search_timer is not None:
            GLib.source_remove(self._search_timer)
            self._search_timer = None
        if not raw:
            # Leaving search: the results list may still hold placeholder rows
            # built outside patch_listbox (no _patch_key) — clear it, or
            # patch_listbox would leave them in place and append the whole chat
            # list below them.
            if self._search_mode:
                clear_listbox(self._list)
                self._chats_more_row = None
            self._search_mode = False
            self._render_filtered()
            return
        self._render_filtered()  # instant: matching loaded chats
        self._search_timer = GLib.timeout_add(
            350, lambda: self._run_message_search(raw))

    def _on_search_activate(self, entry) -> None:
        # Enter = search now, skipping the debounce.
        raw = entry.get_text().strip()
        if not raw:
            return
        if self._search_timer is not None:
            GLib.source_remove(self._search_timer)
            self._search_timer = None
        self._run_message_search(raw)

    def _run_message_search(self, query) -> bool:
        self._search_timer = None
        self._search_mode = True

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.search_messages(query)

        run_async(work, lambda res, err: self._on_search_results(query, res, err))
        return False  # one-shot timer

    def _render_chats(self, chats) -> None:
        self._all_chats = chats
        open_id = self._chat_id
        # A chat opened before the list knew it (notification deep link, a
        # just-created chat) got an empty read watermark — adopt the real
        # last_at now, or its row renders bold although it's on screen.
        if open_id is not None and self._read_ids.get(open_id) == "":
            chat = next((c for c in chats if c.get("id") == open_id), None)
            if chat is not None and chat.get("last_at"):
                self._read_ids[open_id] = chat["last_at"]
        if not self._search_mode:  # don't clobber visible search results
            self._render_filtered()
        # ...and its header (name, star/mute, people button) only resolves once
        # the chat is in the list.
        if open_id is not None:
            self._update_header(open_id, self._chat_name)
        self._refresh_presence()
        self._start_presence_timer()

    def _render_filtered(self) -> None:
        chats = self._all_chats
        if self._query:
            chats = [c for c in chats if self._query in (c.get("name", "") or "").lower()]
        if not self._all_chats:
            self._rows_by_id = {}
            self._set_list_message(_("No conversations."))
            return
        if not chats:
            self._rows_by_id = {}
            self._set_list_message(_("No chats match “%s”.") % self._query)
            return
        if self._chats_more_row is not None:
            self._list.remove(self._chats_more_row)
            self._chats_more_row = None
        # Drop placeholder rows ("Loading chats…", "No conversations.") — they
        # carry no _patch_key, so patch_listbox would leave them sitting above
        # the rendered chats forever (a cold cache made the loading row stick).
        child = self._list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            if getattr(child, "_patch_key", None) is None:
                self._list.remove(child)
            child = nxt
        # The open chat stays selected even when it was opened before its row
        # existed (deep link / new chat) — the old selection is empty then.
        selected = ([self._chat_id] if self._chat_id else
                    [r._chat_id for r in self._list.get_selected_rows()
                     if getattr(r, "_chat_id", None)])

        # Group real conversations apart from meeting chats — every Teams
        # video call spawns its own chat, and mixed into one list they drown
        # out the actual conversations. Meetings go under their own header.
        meetings = [c for c in chats if c.get("kind") == "meeting"]
        convos = [c for c in chats if c.get("kind") != "meeting"]
        items = list(convos)
        if meetings:
            items.append({"id": "::meetings::", "section": _("Meetings & calls")})
            items.extend(meetings)

        def factory(chat):
            if chat.get("section"):
                return self._section_row(chat["section"])
            return self._chat_row(chat)

        def update(row, chat):
            if not chat.get("section"):
                self._update_chat_row(row, chat)

        self._rows_by_id = patch_listbox(
            self._list, items, lambda c: c["id"], factory, update,
            selection=selected,
        )

        # "Load older conversations" — only when not filtering by a search query.
        if not self._query and self._chats_next_token:
            self._chats_more_row = Gtk.ListBoxRow(activatable=True, selectable=False)
            self._chats_more_row._more_chats = True
            self._chats_more_row.set_child(self._more_label(_("Load older conversations")))
            self._list.append(self._chats_more_row)

    @staticmethod
    def _more_label(text: str) -> Gtk.Label:
        lbl = Gtk.Label(label=text, margin_top=10, margin_bottom=10)
        lbl.add_css_class("dim-label")
        return lbl

    def _chat_row(self, chat) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=True)
        self._update_chat_row(row, chat)
        return row

    def _update_chat_row(self, row: Gtk.ListBoxRow, chat: dict) -> None:
        # Unread if Graph's read-receipt says so OR the notifier flagged a new
        # message (the source of the red account badge) — so the badge count and
        # the bold rows always agree. Cleared once opened this session.
        notifier = getattr(self._window.get_application(), "notifier", None)
        flagged = bool(notifier and notifier.is_chat_unread(self._account.id, chat["id"]))
        watermark = self._read_ids.get(chat["id"])
        seen = watermark is not None and (chat.get("last_at") or "") <= watermark
        unread = (bool(chat.get("unread")) or flagged) and not seen
        is_meeting = chat.get("kind") == "meeting"
        row._chat_id = chat["id"]
        row._chat_name = chat.get("name", "")

        # Rebuild the row content so avatars/labels stay correct; the row widget
        # itself is reused by patch_listbox to avoid recreating the whole list.
        child = row.get_child()
        if child is not None:
            row.set_child(None)

        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10,
                        margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        avatar = build_avatar(chat, is_meeting, unread, self._presence)
        row._avatar_overlay = avatar
        outer.append(avatar)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True,
                      valign=Gtk.Align.CENTER)  # center against the avatar (1-line rows)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        if is_meeting:
            mic = Gtk.Image.new_from_icon_name("camera-video-symbolic")
            mic.set_valign(Gtk.Align.CENTER)
            mic.add_css_class("dim-label")
            top.append(mic)
        name = Gtk.Label(label=chat.get("name", "") or _("Chat"), xalign=0,
                         hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        name.add_css_class("heading" if unread else "body")
        if not unread:
            name.add_css_class("dim-label")
        top.append(name)
        if chat.get("last_at"):
            when = Gtk.Label(label=relative_time(chat["last_at"]), xalign=1)
            when.add_css_class("dim-label")
            when.add_css_class("caption")
            top.append(when)
        box.append(top)
        preview = (chat.get("preview", "") or "").replace("\n", " ").strip()
        if preview:
            if chat.get("from_me"):
                preview = _("You: %s") % preview
            prev = Gtk.Label(label=preview, xalign=0,
                             ellipsize=Pango.EllipsizeMode.END)
            prev.add_css_class("dim-label")
            prev.add_css_class("caption")
            box.append(prev)
        outer.append(box)
        row.set_child(outer)

    def _refresh_presence(self) -> None:
        """Batch-fetch presence for everyone in the visible 1:1 chats, then
        repaint the rows whose dot changed."""
        if self._account.provider != "microsoft":
            return
        ids = []
        for c in self._all_chats:
            if c.get("kind") in ("oneOnOne", ""):
                ids.extend(c.get("member_ids") or [])
        ids = [i for i in dict.fromkeys(ids) if i]
        if not ids:
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.get_presences(ids)

        run_async(work, self._on_presence)

    def _on_presence(self, result, error) -> bool:
        if error or not result:
            return False
        # Merge, but never DOWNGRADE a known availability to a genuinely UNKNOWN
        # one. Graph returns presence from two paths — the chat-list batch
        # (``_refresh_presence``) and the per-chat member fetch (``_on_members``,
        # fired ~1s after a chat opens) — and the second often comes back
        # "PresenceUnknown"/"" for someone the first already resolved. Letting
        # that overwrite the good value made a dot that just appeared vanish a
        # second later. Keep the better, previously-known value instead.
        #
        # "Offline" is NOT in that guard set: it's an *authoritative* answer from
        # Graph (the person really is offline), not a transient blank. Guarding it
        # like "" / "PresenceUnknown" meant someone who went Available → Offline
        # kept a stale green dot forever, since the 60s refresh could never write
        # the downgrade. Only "" and "PresenceUnknown" mean "we don't know".
        UNKNOWN = ("", "PresenceUnknown")
        merged = dict(self._presence)
        for uid, info in result.items():
            avail = (info or {}).get("availability", "")
            if avail in UNKNOWN and uid in merged:
                known = (merged[uid] or {}).get("availability", "")
                if known not in UNKNOWN:
                    continue  # don't clobber a real status with a transient blank
            merged[uid] = info
        changed = merged != self._presence
        self._presence = merged
        # Patch the dots on existing rows IN PLACE — rebuilding the whole list
        # here would drop the selection and scroll back to the top every refresh.
        if changed and not self._search_mode:
            self._apply_presence_to_rows()
        if self._chat_id is not None:
            self._update_header(self._chat_id, self._chat_name)
        return False

    def _apply_presence_to_rows(self) -> None:
        by_id = {c["id"]: c for c in self._all_chats}
        for chat_id, row in self._rows_by_id.items():
            chat = by_id.get(chat_id)
            overlay = getattr(row, "_avatar_overlay", None)
            if chat is None or overlay is None:
                continue
            refresh_presence(overlay, chat, self._presence)
        return None

    def _start_presence_timer(self) -> None:
        if self._presence_source is not None or self._account.provider != "microsoft":
            return
        self._refresh_own_presence()
        # Refresh every 60s — presence is "soft" state; Teams itself is ~minutes.
        self._presence_source = GLib.timeout_add_seconds(60, self._presence_tick)

    def _presence_tick(self) -> bool:
        if self.get_root() is None:  # widget gone — stop the timer
            self._presence_source = None
            return False
        self._refresh_presence()
        self._refresh_own_presence()
        return True

    # -- own presence (status picker) ------------------------------------
    # Expiry choices for a manual status: (label, seconds or None). "Today"
    # is resolved to the time left until local midnight when applied; None
    # leaves Graph's default (1 day for Busy/DND, 7 days otherwise).
    _STATUS_EXPIRY = (
        (_("1 hour"), 3600),
        (_("4 hours"), 4 * 3600),
        (_("Today"), "today"),
        (_("Don't clear"), None),
    )

    def _build_status_button(self) -> Gtk.MenuButton:
        btn = Gtk.MenuButton(tooltip_text=_("Your status"))
        btn.add_css_class("flat")
        btn.add_css_class("cloudy-me-presence")
        self._me_avatar = own_avatar(self._account.display_name)
        btn.set_child(self._me_avatar)

        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        self._me_status_lbl = Gtk.Label(xalign=0, margin_start=6, margin_bottom=4)
        self._me_status_lbl.add_css_class("heading")
        box.append(self._me_status_lbl)
        for avail, label in OWN_STATUSES:
            item = Gtk.Button()
            item.add_css_class("flat")
            row = Gtk.Box(spacing=10)
            dot = presence_dot(avail, size=10) or Gtk.Box()
            dot.set_valign(Gtk.Align.CENTER)
            row.append(dot)
            row.append(Gtk.Label(label=label, xalign=0))
            item.set_child(row)
            item.connect("clicked", lambda _b, a=avail: self._set_my_status(a))
            box.append(item)
        box.append(Gtk.Separator(margin_top=4, margin_bottom=4))
        exp_row = Gtk.Box(spacing=8, margin_start=6, margin_end=2)
        exp_lbl = Gtk.Label(label=_("Clear after"), xalign=0, hexpand=True)
        exp_lbl.add_css_class("dim-label")
        exp_row.append(exp_lbl)
        self._me_expiry = Gtk.DropDown.new_from_strings(
            [label for label, _secs in self._STATUS_EXPIRY])
        self._me_expiry.set_selected(2)  # Today — Teams' default
        exp_row.append(self._me_expiry)
        box.append(exp_row)
        reset = Gtk.Button(label=_("Reset status"), margin_top=4)
        reset.add_css_class("flat")
        reset.connect("clicked", lambda *_a: self._reset_my_status())
        box.append(reset)
        # Missing Presence.ReadWrite grant: inline hint + Re-sign in.
        self._me_err = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                               margin_top=6, visible=False)
        hint = Gtk.Label(
            label=_("Sharing your status needs a new permission. "
                    "Sign in again to grant it."),
            xalign=0, wrap=True, max_width_chars=28)
        hint.add_css_class("caption")
        self._me_err.append(hint)
        resign = Gtk.Button(label=_("Re-sign in"))
        resign.connect("clicked", lambda *_a: self._resign_for_presence())
        self._me_err.append(resign)
        box.append(self._me_err)
        pop.set_child(box)
        pop.connect("show", lambda *_a: self._on_status_menu_shown())
        btn.set_popover(pop)
        self._show_my_presence("")
        return btn

    def _presence_publisher(self):
        return getattr(self._window.get_application(), "presence", None)

    def _status_expiry(self):
        """(ISO-8601 duration or None, wall-clock expiry or None) for the
        selected "Clear after" choice."""
        idx = self._me_expiry.get_selected() if self._me_expiry else 3
        secs = self._STATUS_EXPIRY[min(idx, len(self._STATUS_EXPIRY) - 1)][1]
        if secs == "today":
            now = datetime.now()
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            secs = int((midnight.timestamp() + 86400) - now.timestamp())
        if secs is None:
            return None, None
        minutes = max(5, secs // 60)  # Graph's minimum is 5 minutes
        return f"PT{minutes}M", time.time() + minutes * 60

    def _show_my_presence(self, availability: str) -> None:
        """Paint the own-avatar dot + the menu heading."""
        if self._me_btn is None:
            return
        self._my_presence = availability or ""
        set_avatar_presence(self._me_avatar, self._my_presence)
        text = presence_label(self._my_presence) or _("Status unknown")
        pub = self._presence_publisher()
        manual = pub.manual(self._account.id) if pub is not None else None
        if manual:
            st = pub.state(self._account.id)
            if st.manual_until:
                text = _("%(status)s · until %(time)s") % {
                    "status": text,
                    "time": datetime.fromtimestamp(st.manual_until).strftime("%H:%M")}
        self._me_status_lbl.set_text(text)
        self._me_btn.set_tooltip_text(_("Your status: %s") % text)
        if pub is not None:
            self._me_err.set_visible(pub.error(self._account.id) == "scope")

    def _on_status_menu_shown(self) -> None:
        self._show_my_presence(self._my_presence)
        self._refresh_own_presence()

    def _refresh_own_presence(self) -> None:
        if self._me_btn is None:
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            fetch = getattr(client, "get_my_presence", None)
            return fetch() if fetch is not None else None

        run_async(work, self._on_own_presence)

    def _on_own_presence(self, result, error) -> bool:
        if error or not result:
            return False  # soft state: keep the last known dot
        self._show_my_presence(result.get("availability", ""))
        return False

    def _set_my_status(self, availability: str) -> None:
        if self._me_btn is not None:
            self._me_btn.popdown()
        expiration, until = self._status_expiry()

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            client.set_preferred_presence(availability, expiration)

        run_async(work, lambda _r, err: self._on_status_set(availability, until, err))

    def _reset_my_status(self) -> None:
        if self._me_btn is not None:
            self._me_btn.popdown()

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            client.clear_preferred_presence()

        run_async(work, lambda _r, err: self._on_status_set(None, None, err))

    def _on_status_set(self, availability, until, error) -> bool:
        pub = self._presence_publisher()
        if error:
            if is_scope_error(error) or error.startswith(("Graph 403", "Graph 401")):
                if pub is not None:
                    pub.state(self._account.id).error = "scope"
                self._me_err.set_visible(True)
                self._window.add_toast(
                    _("Changing your status needs you to sign in again"))
            else:
                self._window.add_toast(
                    _("Couldn't change your status: %s") % friendly_error(error))
            return False
        if pub is not None:
            pub.set_manual(self._account.id, availability, until)
            # The write grant evidently works now: un-park the heartbeat.
            if pub.error(self._account.id):
                pub.retry(self._account.id)
        if availability:
            self._show_my_presence(availability)  # optimistic; refreshed below
        # Teams aggregates asynchronously — re-read shortly for the real value.
        GLib.timeout_add_seconds(3, lambda: self._refresh_own_presence() and False)
        return False

    def _resign_for_presence(self) -> None:
        if self._me_btn is not None:
            self._me_btn.popdown()
        self._window.sign_in_account(self._account)

    # -- conversation header ---------------------------------------------
    def _update_header(self, chat_id, name: str) -> None:
        chat = next((c for c in self._all_chats if c["id"] == chat_id), None)
        title = name or (chat or {}).get("name", "") or _("Conversation")
        self._header_title.set_title(title)
        self._update_star(chat_id, title)
        kind = (chat or {}).get("kind", "")
        is_group = kind == "group"
        is_ms = self._account.provider == "microsoft"
        # Group chats get the full roster (rename / add / remove). A 1:1 gets the
        # same button as an "add people" affordance: Teams can't add to a 1:1 in
        # place, so adding someone starts a fresh group chat with both people.
        self._members_btn.set_visible(bool(chat) and is_ms
                                      and kind in ("group", "oneOnOne"))
        self._members_btn.set_tooltip_text(
            _("People in this chat") if is_group
            else _("Add people (starts a group chat)"))
        self._more_btn.set_visible(bool(chat_id) and is_ms)
        self._join_btn.set_visible(bool((chat or {}).get("join_url")))
        subtitle = ""
        if chat is not None:
            if is_group:
                n = chat.get("member_count") or len(self._chat_members) or 0
                subtitle = _("%d people") % n if n else _("Group chat")
            else:
                ids = chat.get("member_ids") or []
                if len(ids) == 1:
                    avail = (self._presence.get(ids[0]) or {}).get("availability", "")
                    subtitle = presence_label(avail)
        self._header_title.set_subtitle(subtitle)

    def _update_star(self, chat_id, title: str) -> None:
        self._star_chat_name = title
        active = bool(chat_id)
        self._star_btn.set_visible(active)
        self._mute_btn.set_visible(active)
        if active:
            pinned = is_pinned(self._account, "chat", "teams", chat_id)
            self._star_btn.set_icon_name(
                "starred-symbolic" if pinned else "non-starred-symbolic")
            self._refresh_mute_icon(chat_id)

    def _refresh_mute_icon(self, chat_id) -> None:
        muted = is_muted(self._account, "chat", chat_id)
        self._mute_btn.set_icon_name(
            "notifications-disabled-symbolic" if muted
            else "preferences-system-notifications-symbolic")
        self._mute_btn.set_tooltip_text(
            _("Unmute this chat") if muted else _("Mute notifications for this chat"))

    def _on_mute_clicked(self, _btn) -> None:
        if not self._chat_id:
            return
        muted = toggle_mute(self._window, self._account, kind="chat", sid=self._chat_id)
        self._refresh_mute_icon(self._chat_id)
        self._window.add_toast(_("Chat muted") if muted else _("Chat unmuted"))

    def _on_star_clicked(self, _btn) -> None:
        if not self._chat_id:
            return
        pinned = toggle_pin(
            self._window, self._account, kind="chat", source="teams",
            sid=self._chat_id,
            name=self._star_chat_name or self._chat_name or _("Chat"))
        self._star_btn.set_icon_name(
            "starred-symbolic" if pinned else "non-starred-symbolic")
        self._window.add_toast(
            _("Chat starred") if pinned else _("Chat unstarred"))

    # -- conversation actions menu ----------------------------------------
    def _open_chat_dict(self):
        return next((c for c in self._all_chats if c["id"] == self._chat_id), None)

    def _join_meeting(self) -> None:
        url = (self._open_chat_dict() or {}).get("join_url")
        if url:
            self._window.open_uri(url)

    def _on_more_clicked(self, button) -> None:
        chat = self._open_chat_dict() or {}
        pop = Gtk.Popover()
        pop.add_css_class("menu")
        pop.set_parent(button)
        pop.connect("closed", lambda p: p.unparent() if p.get_parent() else None)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)

        def item(icon, label, fn, *, destructive=False):
            btn = Gtk.Button(has_frame=False)
            btn.add_css_class("flat")
            if destructive:
                btn.add_css_class("error")
            row = Gtk.Box(spacing=12)
            row.append(Gtk.Image.new_from_icon_name(icon))
            row.append(Gtk.Label(label=label, xalign=0, hexpand=True))
            btn.set_child(row)
            btn.connect("clicked", lambda *_a: (pop.popdown(), fn()))
            box.append(btn)

        if chat.get("join_url"):
            item("camera-video-symbolic", _("Join Meeting"), self._join_meeting)
        item("view-pin-symbolic", _("Show Pinned Messages"), self._show_pins)
        item("view-conceal-symbolic", _("Hide Chat"),
             lambda: self._chat_membership_action("hide"))
        if chat.get("kind") == "group":
            item("system-log-out-symbolic", _("Leave Chat…"),
                 self._confirm_leave, destructive=True)
        pop.set_child(box)
        pop.popup()

    def _confirm_leave(self) -> None:
        """Leaving a group chat can't be undone from here (someone has to add
        you back), so ask first."""
        chat = self._open_chat_dict() or {}
        dialog = Adw.AlertDialog(
            heading=_("Leave Chat?"),
            body=_("You won't get new messages from “%s” unless someone adds "
                   "you back.") % (chat.get("name") or _("this chat")))
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("leave", _("Leave"))
        dialog.set_response_appearance("leave", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, r: r == "leave"
                       and self._chat_membership_action("leave"))
        dialog.present(self._window)

    def _chat_membership_action(self, op: str) -> None:
        """Hide (Teams' "Hide": the chat returns with its next message) or
        leave the open chat, then drop it from the list."""
        chat_id = self._chat_id
        if chat_id is None:
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            if op == "leave":
                client.leave_chat(chat_id)
            else:
                client.hide_chat(chat_id)
            return None

        run_async(work, lambda _r, err: self._on_membership_done(chat_id, op, err))

    def _on_membership_done(self, chat_id, op, error) -> bool:
        if error:
            self._window.add_toast(
                (_("Couldn't leave the chat: %s") if op == "leave"
                 else _("Couldn't hide the chat: %s")) % friendly_error(error))
            return False
        self._window.add_toast(_("Left the chat") if op == "leave" else _("Chat hidden"))
        self._all_chats = [c for c in self._all_chats if c.get("id") != chat_id]
        self._cache().set(f"{self._account.id}:chats", self._all_chats)
        if chat_id == self._chat_id:
            self._close_chat()
        if not self._search_mode:
            self._render_filtered()
        return False

    def _close_chat(self) -> None:
        """Back to the "No chat selected" state (after hide/leave)."""
        self._stop_poll()
        self._clear_thread()
        self._chat_id = None
        self._chat_name = ""
        self._set_notifier_open_chat(None)
        self._set_pins([])
        for w in (self._entry, self._emoji_btn, self._bold_btn,
                  self._italic_btn, self._attach_btn):
            w.set_sensitive(False)
        for w in (self._members_btn, self._star_btn, self._mute_btn,
                  self._more_btn, self._join_btn):
            w.set_visible(False)
        self._header_title.set_title(_("Conversation"))
        self._header_title.set_subtitle("")
        self._reader.set_child(status_page(
            "user-available-symbolic", _("No chat selected"),
            _("Pick a conversation from the list to read it here.")))
        self._split.set_show_content(False)

    # -- pinned messages ---------------------------------------------------
    def _build_pin_bar(self) -> Gtk.Widget:
        bar = Gtk.Box(spacing=8, margin_start=10, margin_end=6, margin_top=4,
                      margin_bottom=4, visible=False)
        bar.add_css_class("cloudy-pin-bar")
        bar.append(Gtk.Image.new_from_icon_name("view-pin-symbolic"))
        self._pin_btn = Gtk.Button(has_frame=False, hexpand=True)
        self._pin_btn.add_css_class("flat")
        self._pin_lbl = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self._pin_btn.set_child(self._pin_lbl)
        self._pin_btn.connect("clicked", lambda *_a: self._show_pins())
        bar.append(self._pin_btn)
        unpin = Gtk.Button(icon_name="window-close-symbolic",
                           tooltip_text=_("Unpin"), valign=Gtk.Align.CENTER)
        unpin.add_css_class("flat")
        unpin.add_css_class("circular")
        unpin.connect("clicked", lambda *_a: self._pins and self._unpin(self._pins[0]))
        bar.append(unpin)
        return bar

    def _load_pins(self, chat_id) -> None:
        if not self._supports_rich():
            self._set_pins([])
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            if not hasattr(client, "list_pinned_messages"):
                return []
            return client.list_pinned_messages(chat_id)

        def done(pins, error) -> bool:
            if chat_id == self._chat_id:
                self._set_pins([] if error else (pins or []))
            return False

        run_async(work, done)

    def _set_pins(self, pins) -> None:
        self._pins = list(pins)
        if not self._pins:
            self._pin_bar.set_visible(False)
            return
        msg = self._pins[0]["message"]
        who = _("You") if msg.get("is_mine") else (msg.get("from") or "")
        snippet = (msg.get("text") or _("(attachment)")).replace("\n", " ")
        text = f"{who}: {snippet}" if who else snippet
        if len(self._pins) > 1:
            text = _("%(text)s  (+%(n)d more)") % {"text": text,
                                                   "n": len(self._pins) - 1}
        self._pin_lbl.set_text(text)
        self._pin_btn.set_tooltip_text(_("Jump to the pinned message"))
        self._pin_bar.set_visible(True)

    def _pinned_entry(self, mid):
        return next((p for p in self._pins
                     if (p.get("message") or {}).get("id") == mid), None)

    def _show_pins(self) -> None:
        """Jump to the newest pin; with several, cycle through them."""
        if not self._pins:
            self._window.add_toast(_("No pinned messages in this chat"))
            return
        mid = self._pins[0]["message"].get("id")
        if len(self._pins) > 1:  # rotate so the next click shows the next pin
            self._pins = self._pins[1:] + self._pins[:1]
            self._set_pins(self._pins)
        if mid:
            self._scroll_to_message(mid)

    def _pin_message(self, msg) -> None:
        chat_id, mid = self._chat_id, msg.get("id")
        if not chat_id or not mid:
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.pin_chat_message(chat_id, mid)

        run_async(work, lambda _r, err: self._on_pin_changed(
            chat_id, err, _("Couldn't pin the message: %s")))

    def _unpin(self, pin) -> None:
        chat_id, pin_id = self._chat_id, (pin or {}).get("pin_id")
        if not chat_id or not pin_id:
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            client.unpin_chat_message(chat_id, pin_id)
            return None

        run_async(work, lambda _r, err: self._on_pin_changed(
            chat_id, err, _("Couldn't unpin the message: %s")))

    def _on_pin_changed(self, chat_id, error, failure) -> bool:
        if error:
            self._window.add_toast(failure % friendly_error(error))
        if chat_id == self._chat_id:
            self._load_pins(chat_id)
        return False

    # -- adaptive open-thread poll ---------------------------------------
    # While a chat is open we re-fetch its newest page on a short interval so
    # incoming messages appear without a manual refresh — Teams-like liveness
    # without push infrastructure. The cadence backs off when the window isn't
    # focused (you're not watching) to save battery/network.
    _POLL_ACTIVE = 5    # seconds, window focused
    _POLL_IDLE = 30     # seconds, window unfocused

    def _start_poll(self) -> None:
        self._stop_poll()
        self._poll_source = GLib.timeout_add_seconds(self._POLL_ACTIVE,
                                                     self._poll_tick)

    def _stop_poll(self) -> None:
        if self._poll_source is not None:
            GLib.source_remove(self._poll_source)
            self._poll_source = None

    def _poll_tick(self) -> bool:
        if self.get_root() is None or self._chat_id is None:
            self._poll_source = None
            return False  # view gone / no open chat — stop
        # Watching = window focused AND the Chat tab on screen; otherwise back
        # off (the notifier still covers new-message alerts for a hidden tab).
        root = self.get_root()
        focused = self.get_mapped()
        if focused and hasattr(root, "is_active"):
            focused = root.is_active()
        self._kick_poll()
        # Re-arm at the cadence that matches the current focus state.
        delay = self._POLL_ACTIVE if focused else self._POLL_IDLE
        self._poll_source = GLib.timeout_add_seconds(delay, self._poll_tick)
        return False  # we re-armed manually (cadence may have changed)

    def _kick_poll(self) -> None:
        """One poll fetch of the open chat — unless one is already in flight (a
        slow network would otherwise pile up requests whose answers land out
        of order), older history is loading, or search results are showing."""
        chat_id = self._chat_id
        if (chat_id is None or self._msg_loading or self._search_mode
                or self._poll_inflight == chat_id):
            return
        self._poll_inflight = chat_id
        self._poll_fetch(chat_id)
        self._kick_modified(chat_id)

    def _poll_fetch(self, chat_id) -> None:
        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_chat_messages_page(chat_id)

        run_async(work, lambda res, err: self._on_poll(chat_id, res, err))

    def _on_poll(self, chat_id, result, error) -> bool:
        if self._poll_inflight == chat_id:
            self._poll_inflight = None
        if error or chat_id != self._chat_id or not result:
            return False  # transient failure / switched away — try again next tick
        messages, next_token = result
        self._seed_mod_mark(chat_id, messages)
        merged = self._merge_page(self._cached_messages(chat_id), messages)
        self._unhide_tombstones(merged)
        if self._thread_signature(self._visible(merged)) == self._thread_sig:
            return False  # nothing changed — leave the thread (and scroll) alone
        self._store_page(chat_id, merged, messages, next_token)
        self._render_thread(chat_id, merged)
        self._ack_open_chat(chat_id, merged)
        return False

    # -- modified-since poll (reactions / edits / deletes on older messages)
    # The page poll only sees the newest page (ordered by createdDateTime), so
    # a reaction or edit on anything above it never arrived. Alongside it, a
    # throttled GET ...?$orderby=lastModifiedDateTime desc&$filter=
    # lastModifiedDateTime gt {watermark} returns exactly what changed; rows
    # already in the thread are patched in place (one bubble swap each, no
    # rebuild, scroll held). A rejected filter (400) silently disables it.
    _MOD_POLL_SECONDS = 15

    def _seed_mod_mark(self, chat_id, messages) -> None:
        """First page of a chat: start its watermark at the newest change the
        page already reflects (server stamps — no local-clock skew)."""
        if chat_id in self._mod_marks:
            return
        newest = max(((m.get("modified") or m.get("sent") or "")
                      for m in messages or ()), default="")
        if not newest:
            newest = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self._mod_marks[chat_id] = newest

    def _kick_modified(self, chat_id) -> None:
        if (self._mod_unsupported or self._account.provider != "microsoft"
                or self._mod_inflight == chat_id):
            return
        since = self._mod_marks.get(chat_id)
        if not since:
            return
        now = time.monotonic()
        if now - self._mod_polled_at < self._MOD_POLL_SECONDS:
            return
        self._mod_polled_at = now
        self._mod_inflight = chat_id

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            fetch = getattr(client, "chat_messages_modified_since", None)
            return fetch(chat_id, since) if fetch is not None else None

        run_async(work, lambda res, err: self._on_modified(chat_id, res, err))

    def _on_modified(self, chat_id, result, error) -> bool:
        if self._mod_inflight == chat_id:
            self._mod_inflight = None
        if error:
            if "Graph 400" in error:
                self._mod_unsupported = True  # filter rejected: page-only polling
            return False
        if result is None:
            self._mod_unsupported = True  # client can't do it (e.g. Google)
            return False
        rows, newest = result
        if newest:
            cur = self._mod_marks.get(chat_id, "")
            a, b = parse_iso_utc(newest), parse_iso_utc(cur)
            if not cur or (a is not None and (b is None or a > b)):
                self._mod_marks[chat_id] = newest
        self._apply_modified(chat_id, rows)
        return False

    def _apply_modified(self, chat_id, rows) -> None:
        """Patch cached (and, for the open chat, rendered) messages with their
        modified versions. Rows we don't hold are ignored: new messages arrive
        through the page poll, unloaded history renders fresh when paged in."""
        cached = self._cached_messages(chat_id)
        if not cached or not rows:
            return
        index = {m.get("id"): i for i, m in enumerate(cached) if m.get("id")}
        changed = []
        for row in rows:
            i = index.get(row.get("id"))
            if i is None:
                continue
            old = cached[i]
            if (self._msg_sig(old) == self._msg_sig(row)
                    and bool(old.get("deleted")) == bool(row.get("deleted"))):
                continue
            cached[i] = row
            changed.append(row)
        if not changed:
            return
        self._cache().set(self._msg_key(chat_id), cached)
        if chat_id != self._chat_id:
            return
        adj = self._thread_scroll.get_vadjustment()
        hold = not self._autoscroll
        if hold:
            self._pin_value = adj.get_value()
        for row in changed:
            if row.get("id") in self._deleted_ids or not self._has_content(row):
                continue
            self._update_one_bubble(row)
        if hold:
            self._hold_position()

    def _ack_open_chat(self, chat_id, messages) -> None:
        """Messages just rendered in the open, focused chat are read by
        definition: advance the local watermark and the server read marker, and
        re-clear the notifier flag. open_chat only did this once, so the badge
        could light up (and stick) for the conversation being watched."""
        root = self.get_root()
        if (root is None or not self.get_mapped()
                or (hasattr(root, "is_active") and not root.is_active())):
            return
        newest = max((m.get("sent") or "" for m in messages), default="")
        if newest and newest > self._read_ids.get(chat_id, ""):
            self._mark_read_server(chat_id)
        notifier = getattr(self._window.get_application(), "notifier", None)
        if notifier is not None and hasattr(notifier, "mark_chat_read"):
            notifier.mark_chat_read(self._account.id, chat_id)
        self._mark_row_read(chat_id, upto=newest)

    # -- group roster / management popover --------------------------------
    def _on_show_members(self, button) -> None:
        pop = Gtk.Popover()
        pop.set_parent(button)
        pop.connect("closed", lambda p: p.unparent() if p.get_parent() else None)
        self._members_pop = pop
        chat = next((c for c in self._all_chats if c["id"] == self._chat_id), None)
        is_group = bool(chat) and chat.get("kind") == "group"
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=10, margin_bottom=10, margin_start=10, margin_end=10)
        box.set_size_request(280, -1)

        if is_group:
            # Rename the group (1:1 chats have no topic).
            rename_row = Gtk.Box(spacing=6)
            topic = Gtk.Entry(hexpand=True, placeholder_text=_("Group name"),
                              text=self._header_title.get_title())
            rename_btn = Gtk.Button(icon_name="document-edit-symbolic",
                                    tooltip_text=_("Rename"))
            rename_btn.connect("clicked",
                               lambda *_a: self._rename_chat(topic.get_text()))
            rename_row.append(topic)
            rename_row.append(rename_btn)
            box.append(rename_row)
            box.append(Gtk.Separator())

        # Current members. Remove buttons only make sense in a group; a 1:1 just
        # lists the other person for context above the "add people" field.
        roster = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        roster.add_css_class("boxed-list")
        for m in self._chat_members:
            roster.append(self._member_row(m, removable=is_group))
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    max_content_height=240, propagate_natural_height=True)
        scroll.set_child(roster)
        box.append(scroll)

        if not is_group:
            hint = Gtk.Label(
                label=_("Adding someone starts a new group chat."),
                wrap=True, xalign=0)
            hint.add_css_class("dim-label")
            hint.add_css_class("caption")
            box.append(hint)

        # Add someone (adds to the group, or promotes a 1:1 into a new group).
        add_row = Gtk.Box(spacing=6, margin_top=4)
        add_entry = Gtk.Entry(
            hexpand=True,
            placeholder_text=(_("Add by email…") if is_group
                              else _("Add people by email…")))
        add_entry.connect("activate", lambda e: self._add_member(e.get_text()))
        add_btn = Gtk.Button(icon_name="list-add-symbolic", tooltip_text=_("Add"))
        add_btn.connect("clicked", lambda *_a: self._add_member(add_entry.get_text()))
        add_row.append(add_entry)
        add_row.append(add_btn)
        box.append(add_row)

        pop.set_child(box)
        pop.popup()

    def _member_row(self, m, removable: bool = True) -> Gtk.Widget:
        row = Adw.ActionRow(title=esc(m.get("name", "") or m.get("email", "")))
        avail = (self._presence.get(m.get("id")) or {}).get("availability", "")
        dot = presence_dot(avail)
        if dot is not None:
            dot.set_valign(Gtk.Align.CENTER)
            row.add_prefix(dot)
        if m.get("email"):
            row.set_subtitle(esc(m["email"]))
        if removable:
            remove = Gtk.Button(icon_name="list-remove-symbolic",
                                valign=Gtk.Align.CENTER, tooltip_text=_("Remove"))
            remove.add_css_class("flat")
            remove.connect("clicked", lambda *_a: self._remove_member(m))
            row.add_suffix(remove)
        return row

    def _rename_chat(self, topic: str) -> None:
        topic = topic.strip()
        chat_id = self._chat_id
        if not topic or chat_id is None:
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            client.rename_chat(chat_id, topic)
            return None

        run_async(work, lambda _r, err: self._on_group_changed(chat_id, err))
        if self._members_pop is not None:
            self._members_pop.popdown()

    def _add_member(self, email: str) -> None:
        email = email.strip()
        chat_id = self._chat_id
        if not email or chat_id is None:
            return
        chat = next((c for c in self._all_chats if c["id"] == chat_id), None)
        if chat is not None and chat.get("kind") == "oneOnOne":
            # Graph can't add a member to a 1:1 — Teams instead starts a new
            # group chat with the existing person plus the new one. Do the same.
            self._promote_to_group(chat, email)
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            client.add_chat_member(chat_id, email)
            return None

        run_async(work, lambda _r, err: self._on_group_changed(chat_id, err))
        if self._members_pop is not None:
            self._members_pop.popdown()

    def _promote_to_group(self, chat, email: str) -> None:
        """Turn the open 1:1 into a fresh group chat with the existing
        participant(s) + ``email`` (Teams' "add people to a 1:1" behaviour)."""
        # member_ids are the *other* participants' AAD ids (self excluded);
        # start_group_chat accepts AAD ids and UPNs/emails interchangeably.
        recipients = list(dict.fromkeys(
            [*(chat.get("member_ids") or []), email]))
        if self._members_pop is not None:
            self._members_pop.popdown()
        self._window.add_toast(_("Starting a group chat…"))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.start_group_chat(recipients)

        run_async(work, self._on_promoted)

    def _on_promoted(self, chat_id, error) -> bool:
        if error:
            self._window.add_toast(
                _("Couldn't start the group chat: %s") % friendly_error(error))
            return False
        self._cache().invalidate(prefix=f"{self._account.id}:chats")
        self._load_chats()
        if chat_id:
            self.open_chat(chat_id)
        return False

    def _remove_member(self, member) -> None:
        chat_id, mid = self._chat_id, member.get("membership_id")
        if chat_id is None or not mid:
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            client.remove_chat_member(chat_id, mid)
            return None

        run_async(work, lambda _r, err: self._on_group_changed(chat_id, err))
        if self._members_pop is not None:
            self._members_pop.popdown()

    def _on_group_changed(self, chat_id, error) -> bool:
        if error:
            self._window.add_toast(_("Couldn't update the group: %s") % friendly_error(error))
            return False
        self._cache().invalidate(prefix=f"{self._account.id}:chat-members:{chat_id}")
        self._cache().invalidate(prefix=f"{self._account.id}:chats")
        self._load_members(chat_id)
        self._load_chats()
        if chat_id == self._chat_id:
            self._update_header(chat_id, self._chat_name)
        return False

    # -- emoji picker + text formatting -----------------------------------
    # Teams' quick-reaction row (like, heart, laugh, surprised, sad, angry).
    _QUICK_REACTIONS = ("👍", "❤️", "😆", "😮", "😢", "😠")
    _EMOJI = ("😀", "😁", "😂", "🤣", "😊", "😍", "😘", "😎", "🤔", "😴",
              "👍", "👎", "👏", "🙏", "💪", "🔥", "🎉", "❤️", "💯", "✅",
              "👀", "🙌", "😢", "😡", "🤯", "🥳", "🚀", "⭐", "💡", "☕")

    def _on_emoji_picker(self, button) -> None:
        # GTK's full emoji chooser (search, categories, skin tones, recents).
        pop = Gtk.EmojiChooser()
        pop.set_parent(button)
        pop.connect("closed", lambda p: p.unparent() if p.get_parent() else None)
        pop.connect("emoji-picked", lambda _c, e: self._insert_text(e))
        pop.popup()

    def _insert_text(self, text: str) -> None:
        pos = self._entry.get_position()
        self._entry.get_buffer().insert_text(pos, text, -1)
        self._entry.set_position(pos + len(text))
        self._entry.grab_focus()

    def _wrap_selection(self, marker: str) -> None:
        """Wrap the selected text (or the caret) in a markdown ``marker`` so the
        send path renders it bold/italic. With no selection, drop the markers at
        the caret and place the cursor between them."""
        buf = self._entry.get_buffer()
        bounds = self._entry.get_selection_bounds()
        if bounds:
            start, end = bounds[0], bounds[1]
            sel = self._entry.get_chars(start, end)
            buf.delete_text(start, end - start)
            wrapped = f"{marker}{sel}{marker}"
            buf.insert_text(start, wrapped, -1)
            self._entry.set_position(start + len(wrapped))
        else:
            pos = self._entry.get_position()
            buf.insert_text(pos, marker + marker, -1)
            self._entry.set_position(pos + len(marker))
        self._entry.grab_focus()

    # -- a chat thread ----------------------------------------------------
    def _on_chat_activated(self, _list, row) -> None:
        if getattr(row, "_more_chats", False):
            self._load_more_chats()
            return
        cid = getattr(row, "_chat_id", None)
        if cid:  # search hits can carry an empty chat_id — never open_chat("")
            self.open_chat(cid, getattr(row, "_chat_name", ""))
            # A search hit targets one message: land on (and flash) it once the
            # thread loads, reusing the forward-jump machinery. Set AFTER
            # open_chat, which resets the pending scroll on entry.
            mid = getattr(row, "_message_id", None)
            if mid:
                self._pending_scroll_mid = mid

    # -- new chat ---------------------------------------------------------
    def _on_new_chat(self, _btn) -> None:
        self._open_new_chat()

    def _open_new_chat(self, body: str = "") -> None:
        from .chat_compose import ChatComposeWindow

        def create(recipients, topic, text):
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            if len(recipients) > 1:
                return client.start_group_chat(recipients, topic, text)
            return client.start_chat(recipients[0], text)

        ChatComposeWindow(self._window, self._account, create_fn=create,
                          on_created=self._on_chat_created, body=body).present()

    def _on_chat_created(self, chat_id) -> None:
        self._cache().invalidate(prefix=f"{self._account.id}:chats")
        self._load_chats()
        if chat_id:
            self.open_chat(chat_id)

    def open_chat(self, chat_id, name: str = "") -> None:
        if chat_id != self._chat_id:
            # Everything below is per-conversation. Re-opening the SAME chat
            # (clicking its row again, a deep link to it) keeps the reply/edit
            # context, picked @mentions and selection the user is working on.
            if self._select_mode:
                self._exit_select_mode()
            self._on_cancel_ctx()  # drop any reply/edit context
            self._hide_mentions()
            self._mentions = []
            self._chat_members = []
            self._image_cache = {}  # drop the previous chat's decoded thumbnails
            self._set_pins([])      # the previous chat's pinned bar
            self._deleted_ids = set()  # locally-deleted marks are per-conversation
            # Tear the old thread down (this also drops an un-acked echo and
            # the "Load older" button reference) so nothing of the previous
            # conversation can be diffed against — or left inside — this one.
            self._clear_thread()
            # A load-older still in flight belongs to the previous chat; its
            # reply is dropped by _on_older, so don't let it block this one.
            self._msg_loading = False
            self._entry.set_text("")  # a half-typed draft stays with its chat…
            self._clear_pending()  # …and so do its staged attachments
        self._chat_id = chat_id
        self._chat_name = name
        # Resume pagination where this chat left off — the cached thread may
        # hold older pages, and starting the cursor over would re-fetch them.
        cursor = self._cache().get(self._cursor_key(chat_id))
        self._msg_next_token = cursor[0] if cursor else None
        self._thread_sig = None
        self._autoscroll = True  # a freshly-opened chat lands on the newest message
        self._anchor_bottom = None
        self._pin_value = None
        self._set_unseen(0)
        self._pending_scroll_mid = None  # set by a forward-quote jump
        self._forward_return_to = None   # chat to bounce back to if the jump 403s
        for btn in (self._entry, self._emoji_btn, self._bold_btn,
                    self._italic_btn):
            btn.set_sensitive(True)
        # Attachments are Teams-only (Google Chat media upload isn't wired), so
        # don't offer a button whose every send is guaranteed to fail.
        self._attach_btn.set_sensitive(self._supports_rich())
        self._load_members(chat_id)
        self._load_pins(chat_id)
        self._reader.set_child(self._thread_overlay)
        self._split.set_show_content(True)
        self._update_header(chat_id, name)
        # Opening a chat clears its "new message" marks: the sidebar red badge
        # (notifier) and the per-row unread dot (grey it out locally), and tells
        # the server so the chat reads as caught-up on the user's other devices.
        notifier = getattr(self._window.get_application(), "notifier", None)
        if notifier is not None and hasattr(notifier, "mark_chat_read"):
            notifier.mark_chat_read(self._account.id, chat_id)
        self._set_notifier_open_chat(chat_id)
        self._mark_row_read(chat_id)
        self._mark_read_server(chat_id)
        row = self._rows_by_id.get(chat_id)
        if row is not None and self._list.get_selected_row() is not row:
            self._list.select_row(row)

        cached = self._cache().get(self._msg_key(chat_id))
        if cached is not None:
            self._render_thread(chat_id, cached[0])
        else:
            self._clear_thread()
            self._thread.append(self._hint_label(_("Loading messages…")))
        # Always revalidate so the older-messages cursor is populated.
        self._load_messages(chat_id)
        self._start_poll()

    def _set_notifier_open_chat(self, chat_id) -> None:
        notifier = getattr(self._window.get_application(), "notifier", None)
        if notifier is not None and hasattr(notifier, "set_open_chat"):
            notifier.set_open_chat(self._account.id if chat_id else None, chat_id)

    def _on_mapped(self) -> None:
        self._set_notifier_open_chat(self._chat_id)
        # Messages that arrived while the tab was hidden were rendered by the
        # poll but deliberately NOT acked (the unmapped view must not mark
        # them read). The next poll won't help either — its signature matches
        # what's on screen — so ack the backlog here, now that the thread is
        # actually visible again.
        if self._chat_id is not None:
            cached = self._cached_messages(self._chat_id)
            if cached:
                self._ack_open_chat(self._chat_id, cached)
            # The poll backs off to the idle cadence while the tab is hidden;
            # catch up now instead of showing a thread up to 30s stale.
            self._kick_poll()

    # -- server-side read state -------------------------------------------
    def _mark_read_server(self, chat_id) -> None:
        if self._account.provider != "microsoft":
            return  # only Teams exposes markChatReadForUser

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            client.mark_chat_read(chat_id)
            return None

        run_async(work, lambda _r, _e: False)  # best-effort; ignore failures

    def _mark_row_read(self, chat_id, upto: str = "") -> None:
        """Grey out a chat's row (advance its read watermark to the newest
        known message time). Must update the row IN PLACE: swapping in a fresh
        row would lose its ``_patch_key``, and the next patch_listbox pass
        would then treat the chat as missing and add a duplicate row."""
        chat = next((c for c in self._all_chats if c["id"] == chat_id), None)
        mark = max(self._read_ids.get(chat_id, ""), upto,
                   (chat or {}).get("last_at") or "")
        if self._read_ids.get(chat_id) == mark:
            return
        self._read_ids[chat_id] = mark
        row = self._rows_by_id.get(chat_id)
        if row is None or chat is None:
            return
        self._update_chat_row(row, chat)

    def _msg_key(self, chat_id) -> str:
        return f"{self._account.id}:chat-messages:{chat_id}"

    def _cursor_key(self, chat_id) -> str:
        # Older-messages cursor, cached beside the thread so pagination
        # survives closing/reopening the chat (invalidating the thread's
        # prefix clears both).
        return f"{self._msg_key(chat_id)}:cursor"

    def _cached_messages(self, chat_id) -> list:
        cached = self._cache().get(self._msg_key(chat_id))
        return list(cached[0]) if cached else []

    def _visible(self, messages) -> list:
        """The messages that actually render: with content, and not hidden as
        locally deleted. Every signature/bookkeeping pass must use this same
        filter, or the rendered and fetched signatures never match again."""
        return [m for m in messages
                if self._has_content(m) and m.get("id") not in self._deleted_ids]

    def _unhide_tombstones(self, messages) -> None:
        """A tombstone the server now returns means its soft-delete has caught
        up: drop the local hide so the "deleted this message" row renders."""
        for m in messages:
            if m.get("deleted") and m.get("id") in self._deleted_ids:
                self._deleted_ids.discard(m["id"])

    def _visible_messages(self, chat_id) -> list:
        return self._visible(self._cached_messages(chat_id))

    @staticmethod
    def _merge_page(cached: list, page: list) -> list:
        """Merge a freshly-fetched newest ``page`` into the ``cached`` thread
        (both oldest-first). The page is authoritative for the window it
        covers: its messages replace their cached versions (edits, reactions),
        cached messages inside that window it no longer returns are dropped
        (deleted server-side), and older history below the window is kept — so
        a poll can never truncate messages the user has paged in (which used to
        wipe just-loaded older messages and re-render them, showing doubles)."""
        if not cached or not page:
            return list(page or cached)
        page_ids = {m.get("id") for m in page if m.get("id")}
        window_start = page[0].get("sent", "") or ""
        # A whole page newer than everything held, sharing no message with it:
        # more arrived since the last fetch than one page carries (a burst, or
        # the laptop slept). Gluing the two together would hide the messages
        # in between forever — the older-page cursor points below the page.
        # Start over from this page; "load older" then walks back through
        # the gap.
        newest_cached = max((m.get("sent", "") or "" for m in cached), default="")
        if (not page_ids & {m.get("id") for m in cached}
                and window_start > newest_cached):
            return list(page)
        # <= so a cached message that shares the window-start timestamp (two
        # messages in the same second at the page seam) isn't dropped as
        # "deleted" — the id-set exclusion already prevents duplicates.
        older = [m for m in cached
                 if m.get("id") not in page_ids
                 and (m.get("sent", "") or "") <= window_start]
        return older + list(page)

    def _store_page(self, chat_id, merged, page, next_token) -> None:
        """Persist a merged thread. The page's older-messages cursor is only
        adopted when we hold no history beyond the page — otherwise it would
        reset pagination to just below the newest page and the next "load
        older" would re-fetch (and duplicate) messages already on screen."""
        cache = self._cache()
        cache.set(self._msg_key(chat_id), merged)
        # Also adopt it when no cursor is held at all (e.g. the cached cursor
        # was evicted): a dead cursor would make "load older" unavailable, and
        # re-fetching an overlapping page is harmless now that older pages are
        # deduped by id before rendering.
        if len(merged) == len(page) or self._msg_next_token is None:
            self._msg_next_token = next_token
            cache.set(self._cursor_key(chat_id), next_token)

    def _load_messages(self, chat_id) -> None:
        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_chat_messages_page(chat_id)

        run_async(work, lambda res, error: self._on_messages(chat_id, res, error))

    def _on_messages(self, chat_id, result, error) -> bool:
        if chat_id != self._chat_id:
            return False  # switched away
        if error:
            # A forward jump into a chat we're not a member of 403s — bounce back
            # to where we were instead of stranding on the error page.
            ret = self._forward_return_to
            if ret and ret != chat_id:
                self._forward_return_to = None
                self._window.add_toast(
                    _("Can't open that chat — you may not be a member."))
                self.open_chat(ret)
                return False
            if self._bubble_widgets:
                # A revalidation failed while the (cached) thread is on screen:
                # keep it readable — wiping it to an error page over a
                # transient network blip lost the conversation mid-read.
                self._window.add_toast(
                    _("Couldn't refresh chat: %s") % friendly_error(error))
                return False
            self._clear_thread()
            self._thread.append(status_page(
                "dialog-error-symbolic", _("Couldn't open chat"),
                SCOPE_HINT if is_scope_error(error) else friendly_error(error)))
            return False
        self._forward_return_to = None  # opened fine; no bounce needed
        messages, next_token = result
        self._seed_mod_mark(chat_id, messages)
        merged = self._merge_page(self._cached_messages(chat_id), messages)
        self._unhide_tombstones(merged)
        self._store_page(chat_id, merged, messages, next_token)
        self._render_thread(chat_id, merged)
        # A forward-quote jump asked to land on a specific message; do it once the
        # thread has laid out (a beat after render so coordinates are valid).
        if self._pending_scroll_mid:
            GLib.timeout_add(200, self._flush_pending_scroll, chat_id)
        return False

    def _flush_pending_scroll(self, chat_id) -> bool:
        mid = self._pending_scroll_mid
        self._pending_scroll_mid = None
        if mid and chat_id == self._chat_id:
            self._scroll_to_message(mid)
        return False  # one-shot

    def _clear_thread(self) -> None:
        self._bubble_widgets = {}
        self._rendered_sigs = []
        self._optimistic = None
        self._older_row = None  # removed below with everything else
        child = self._thread.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._thread.remove(child)
            child = nxt

    @staticmethod
    def _hint_label(text: str) -> Gtk.Label:
        """A dim status line in the thread ("Loading…", "No messages yet").
        Flagged so the optimistic echo can drop just these, not the thread."""
        lbl = Gtk.Label(label=text, css_classes=["dim-label"])
        lbl._thread_hint = True  # type: ignore[attr-defined]
        return lbl

    def _remove_hints(self) -> None:
        child = self._thread.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            if getattr(child, "_thread_hint", False):
                self._thread.remove(child)
            child = nxt

    def _render_thread(self, chat_id, messages) -> None:
        if chat_id != self._chat_id:
            return
        # Skip empty/system rows so a bare timestamp never shows as its own
        # "message" — the time belongs inside a real bubble. Also hide messages
        # we just deleted locally (the server may still echo them briefly).
        messages = self._visible(messages)
        new_sig = self._thread_signature(messages)
        if new_sig == self._thread_sig and self._bubble_widgets:
            return  # nothing visible changed — leave the thread (and scroll) alone
        # If the user has scrolled up (not pinned to the bottom), preserve their
        # position across the update instead of snapping to the newest message —
        # so a background refresh (poll), a reaction, or an edit doesn't yank the
        # view up/down. Anchor to the distance-from-bottom (restored in
        # _on_thread_resized once the new content lays out).
        adj = self._thread_scroll.get_vadjustment()
        if not self._autoscroll:
            self._anchor_bottom = adj.get_upper() - adj.get_value()
            # Everything a re-render adds lands at the bottom (new messages)
            # or keeps its height (edits/reactions), so hold the top edge.
            self._pin_value = adj.get_value()
        prev_ids = set(self._bubble_widgets)
        if not messages:
            self._full_render(messages)
            self._thread.append(self._hint_label(_("No messages yet. Say hello!")))
            self._thread_sig = new_sig
            return
        # Fast path: the live thread is an exact prefix of the new one (only new
        # messages were appended — the common case for an incoming message). Just
        # append the new bubbles and fade them in, leaving every existing widget
        # (and its already-decoded image) untouched. No flicker, no image reload,
        # no scroll jump. Anything else (an edit, reaction, or deletion to an
        # older message) falls back to a full rebuild.
        appended = self._appended_only(messages)
        if appended is not None:
            for msg in appended:
                # Adopt the optimistic echo as its now-confirmed message: keep
                # the exact widget (and its decoded image), just flip the status
                # icon Sending→Sent and register it under the real id. No new
                # bubble, no teardown — the thread stays perfectly still.
                opt = self._optimistic
                confirmed_id = (opt or {}).get("confirmed_id")
                opt_match = (
                    opt is not None and opt.get("chat_id") == chat_id
                    and msg.get("is_mine")
                    and ((msg.get("id") == confirmed_id if confirmed_id is not None
                          else (msg.get("text", "") or "").strip()
                          == (opt["text"] or "").strip())))
                if (opt_match and not msg.get("attachments")
                        and not (msg.get("markup") or "").strip()
                        and (msg.get("text", "") or "").strip()
                        == (opt["text"] or "").strip()):
                    # Pure-text echo that renders exactly like the server copy:
                    # adopt the widget in place (no rebuild, no flicker), just
                    # flip Sending→Sent. A rich send (**bold**, @mention) must
                    # NOT be adopted — the echo shows the raw markdown, and once
                    # adopted it was never rebuilt with the real formatting.
                    widget = opt["widget"]
                    self._set_status(widget, "sent")
                    self._optimistic = None
                elif opt_match:
                    # The echo can't show what the server copy does (hosted
                    # images/files, formatting, @mentions), so rebuild just this
                    # bubble in place — otherwise it only appeared after a
                    # manual refresh.
                    old = opt["widget"]
                    self._optimistic = None
                    widget = self._bubble(msg)
                    if old.get_parent() is self._thread:
                        prev = old.get_prev_sibling()
                        self._thread.remove(old)
                        self._thread.insert_child_after(widget, prev)
                    else:
                        self._thread.append(widget)
                else:
                    widget = self._bubble(msg)
                    self._thread.append(widget)
                    self._animate_in(widget)
                if msg.get("id"):
                    self._bubble_widgets[msg["id"]] = widget
        else:
            self._full_render(messages)
        self._rendered_sigs = [self._msg_sig(m) for m in messages]
        self._thread_sig = new_sig
        # Show the single delivery indicator on my most-recent message only.
        self._apply_status(messages)
        # Float this chat to the top of the list (and refresh its preview/time)
        # whenever its newest message advances — sent or received — so the nav
        # order tracks real activity instead of going stale until a full reload.
        last = messages[-1] if messages else None
        if last is not None:
            prev = (last.get("text", "") or "").strip()
            if not prev and last.get("attachments"):
                first = last["attachments"][0]
                prev = (_("(image)") if (first.get("kind") or "image") == "image"
                        and (first.get("content_type") or "image").startswith("image")
                        else first.get("name") or _("(attachment)"))
            self._bump_chat(last.get("sent", ""), prev, last.get("is_mine"),
                            chat_id=chat_id)
        if self._autoscroll:
            self._scroll_to_bottom()
        else:
            if prev_ids:
                fresh = [m for m in messages
                         if m.get("id") not in prev_ids and not m.get("is_mine")
                         and not m.get("system") and not m.get("deleted")]
                if fresh:
                    self._set_unseen(self._unseen + len(fresh))
            self._hold_position()

    def _set_unseen(self, count: int) -> None:
        """Show (or clear) the "N new messages" count on the jump button."""
        self._unseen = max(0, count)
        if self._unseen:
            self._unseen_lbl.set_text(
                ngettext("%d new message", "%d new messages", self._unseen)
                % self._unseen)
            self._unseen_lbl.set_visible(True)
            self._to_bottom_btn.remove_css_class("circular")
            self._to_bottom_btn.add_css_class("pill")
            self._to_bottom_btn.add_css_class("suggested-action")
            self._to_bottom_btn.set_visible(True)
        else:
            self._unseen_lbl.set_visible(False)
            self._to_bottom_btn.remove_css_class("pill")
            self._to_bottom_btn.remove_css_class("suggested-action")
            self._to_bottom_btn.add_css_class("circular")

    def _bump_chat(self, last_at, preview, from_me, *, chat_id) -> None:
        """Move ``chat_id`` to the top of the conversation list and refresh its
        preview/timestamp — but only when ``last_at`` actually advances, so a
        plain chat-open (whose newest message we already have) doesn't needlessly
        rebuild the list."""
        if not last_at:
            return
        chat = next((c for c in self._all_chats if c["id"] == chat_id), None)
        if chat is None or last_at <= (chat.get("last_at") or ""):
            return
        chat["last_at"] = last_at
        if preview is not None:
            chat["preview"] = preview.replace("\n", " ").strip()
        chat["from_me"] = bool(from_me)
        self._all_chats.sort(key=lambda c: c.get("last_at", ""), reverse=True)
        self._cache().set(f"{self._account.id}:chats", self._all_chats)
        if not self._search_mode:
            self._render_filtered()  # re-selects the open chat, now at the top

    def _full_render(self, messages) -> None:
        """Tear down and rebuild every bubble from scratch (used on first open
        and whenever an in-place append can't preserve the thread).

        Failed sends (Retry button + in-memory attachments) and a still-un-acked
        optimistic echo must survive the teardown — destroying them silently
        discards the user's message. They're detached first and re-appended at
        the bottom; the echo is dropped instead if the server copy is already in
        ``messages`` (re-appending it then would duplicate the message)."""
        keep = [w for cid, w in self._failed_bubbles if cid == self._chat_id]
        opt = self._optimistic
        if opt is not None and opt.get("chat_id") == self._chat_id:
            confirmed_id = opt.get("confirmed_id")
            confirmed = any(
                m.get("is_mine")
                and (m.get("id") == confirmed_id if confirmed_id is not None
                     else (m.get("text", "") or "").strip()
                     == (opt["text"] or "").strip())
                for m in messages)
            if confirmed:
                opt = None
            else:
                keep.append(opt["widget"])
        else:
            # An echo from another chat (e.g. a Retry fired while browsing
            # elsewhere) must never be re-appended to this thread.
            opt = None
        for w in keep:
            if w.get_parent() is self._thread:
                self._thread.remove(w)
        self._clear_thread()
        self._optimistic = opt
        if messages:
            self._sync_older_row()
            for msg in messages:
                widget = self._bubble(msg)
                if msg.get("id"):
                    self._bubble_widgets[msg["id"]] = widget
                self._thread.append(widget)
        for w in keep:
            self._thread.append(w)

    def _appended_only(self, messages):
        """If the currently-rendered thread is an unchanged prefix of
        ``messages``, return just the trailing messages that need appending
        (which the caller fades in); otherwise return ``None`` to force a full
        rebuild.

        ``self._rendered_sigs`` tracks only the *confirmed* messages, so an
        un-acked optimistic echo isn't counted in the prefix. When one is
        showing we only take the fast path if the tail is exactly that one
        message now confirmed — then it's adopted in place. Any busier change
        (a second message raced in, an edit) falls back to a clean rebuild."""
        old = self._rendered_sigs
        if not old or len(messages) < len(old):
            return None
        for i, sig in enumerate(old):
            if self._msg_sig(messages[i]) != sig:
                return None
        tail = messages[len(old):]
        opt = self._optimistic
        if opt is not None and opt.get("chat_id") == self._chat_id:
            confirmed_id = opt.get("confirmed_id")
            ok = (len(tail) == 1 and tail[0].get("is_mine")
                  and (tail[0].get("id") == confirmed_id if confirmed_id is not None
                       else (tail[0].get("text", "") or "").strip()
                       == (opt["text"] or "").strip()))
            if not ok:
                return None
        # else: no echo showing in THIS thread (none at all, or one belonging
        # to another chat) — the tail is judged purely on the rendered prefix.
        return tail

    @staticmethod
    def _msg_sig(m):
        """A cheap fingerprint of one message — changes when its text, edit
        state, attachments or reactions change (edited/reacted), so a stale
        bubble is detected and rebuilt."""
        return (m.get("id"), m.get("text"), bool(m.get("edited")),
                len(m.get("attachments") or []),
                tuple(sorted((r.get("emoji"), r.get("count"), bool(r.get("mine")))
                             for r in (m.get("reactions") or []))))

    @classmethod
    def _thread_signature(cls, messages):
        """A cheap fingerprint of the whole visible thread, so the adaptive poll
        only touches the bubbles when something actually changed (new/edited/
        reacted/deleted message) instead of on every tick."""
        return tuple(cls._msg_sig(m) for m in messages)

    @staticmethod
    def _has_content(msg) -> bool:
        # A forwarded/replied message can have no body text and no file
        # attachments of its own (the quoted content lives in `forward`/
        # `reply_to`), so count those too — otherwise it's filtered out as
        # "empty" and the message disappears from the thread. Deleted-message
        # tombstones are deliberately empty and must also pass, or the
        # "X deleted this message" row never renders.
        return (bool((msg.get("text", "") or "").strip())
                or bool(msg.get("attachments"))
                or bool(msg.get("forward"))
                or bool(msg.get("reply_to"))
                or bool(msg.get("deleted")))

    # -- older-message pagination -----------------------------------------
    def _sync_older_row(self) -> None:
        """Show a "Load older" button at the top of the thread when a cursor
        for older messages exists."""
        if self._older_row is not None:
            self._thread.remove(self._older_row)
            self._older_row = None
        if self._msg_next_token:
            btn = Gtk.Button(
                label=_("Loading…") if self._msg_loading else _("Load older messages"),
                halign=Gtk.Align.CENTER, sensitive=not self._msg_loading)
            btn.add_css_class("flat")
            btn.connect("clicked", lambda *_a: self._load_older())
            self._older_row = btn
            self._thread.prepend(btn)

    def _load_older(self) -> None:
        token, chat_id = self._msg_next_token, self._chat_id
        if not token or self._msg_loading:
            return
        self._msg_loading = True
        self._sync_older_row()  # reflect the loading state

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_chat_messages_page(chat_id, page_token=token)

        run_async(work, lambda res, error: self._on_older(chat_id, res, error))

    def _on_older(self, chat_id, result, error) -> bool:
        self._msg_loading = False
        if error or chat_id != self._chat_id:
            self._sync_older_row()
            if error:
                self._window.add_toast(_("Couldn't load more: %s") % friendly_error(error))
            return False
        messages, next_token = result
        self._msg_next_token = next_token
        # Extend the cached thread (older messages go before the current ones),
        # dropping anything already held: pages can overlap (Graph's skiptoken
        # isn't a hard boundary, and a poll may have refreshed the cursor in
        # the meantime), and an un-deduped seam message rendered twice.
        cache = self._cache()
        base = self._cached_messages(chat_id)
        base_ids = {m.get("id") for m in base if m.get("id")}
        messages = [m for m in messages if m.get("id") not in base_ids]
        full = messages + base
        cache.set(self._msg_key(chat_id), full)
        cache.set(self._cursor_key(chat_id), next_token)
        # Anchor the view: remember the distance from the bottom so prepending
        # older bubbles grows the thread upward without moving what's on screen,
        # and hold that anchor every frame while the new bubbles' images decode.
        adj = self._thread_scroll.get_vadjustment()
        self._autoscroll = False
        self._pin_value = None  # growth is ABOVE the viewport: hold the bottom
        self._anchor_bottom = adj.get_upper() - adj.get_value()
        # Prepend the older bubbles above the existing ones, below the button.
        if self._older_row is not None:
            self._thread.remove(self._older_row)
            self._older_row = None
        for msg in reversed(self._visible(messages)):
            widget = self._bubble(msg)
            if msg.get("id"):
                self._bubble_widgets[msg["id"]] = widget
            self._thread.insert_child_after(widget, None)
        self._sync_older_row()
        # Keep the render bookkeeping in step with what's now on screen — older +
        # existing — so the next poll/edit takes the cheap in-place path instead
        # of a full rebuild (which would reload every image and jump the view).
        # Same visibility filter as _render_thread/_on_poll (content AND not
        # locally deleted), or the signatures would never match again.
        shown = self._visible(full)
        self._rendered_sigs = [self._msg_sig(m) for m in shown]
        self._thread_sig = self._thread_signature(shown)
        self._hold_position()
        return False

    # -- scroll plumbing --------------------------------------------------
    _BOTTOM_SLACK = 60  # px from the true bottom still counted as "pinned"

    def _set_scroll(self, adj, value: float) -> None:
        """Move the adjustment ourselves, flagged so ``_on_thread_scrolled``
        doesn't mistake the programmatic move for the user scrolling away."""
        self._adjusting = True
        adj.set_value(value)
        self._adjusting = False

    def _scroll_to_bottom(self, *, animate: bool = False) -> None:
        self._autoscroll = True
        self._anchor_bottom = None
        self._pin_value = None
        self._set_unseen(0)
        self._to_bottom_btn.set_visible(False)
        adj = self._thread_scroll.get_vadjustment()
        target = adj.get_upper() - adj.get_page_size()
        if animate and abs(target - adj.get_value()) > 4:
            self._animate_to(adj, target)
        else:
            self._set_scroll(adj, target)
        # Bubbles + images allocate *after* this call, so the value above lands
        # short of the real bottom. Hold the position every frame for a short
        # settle window (below) instead of a one-shot re-pin, so a late-decoding
        # image can't leave a one-frame "peek" that reads as a jump.
        self._hold_position()

    def _hold_position(self, duration_us: int = 350_000) -> None:
        """Re-assert the pin/anchor on *every* frame for a short settle window.

        Async growth (an image finishing decode, a font/measure pass) lands a
        frame or two after we scroll. Correcting only reactively (on the
        adjustment's ``changed``) leaves a visible one-frame shift each time —
        which, when several older messages with images load at once, reads as the
        view "jumping multiple times". Holding per-frame collapses all of that
        into a single stable position."""
        clock = self._thread_scroll.get_frame_clock()
        if clock is None:  # not realized yet — the reactive handler covers it
            return
        self._hold_until = clock.get_frame_time() + duration_us
        if self._hold_tick is not None:
            return  # already holding; we just extended the window

        def tick(_widget, frame_clock) -> bool:
            adj = self._thread_scroll.get_vadjustment()
            self._reassert_scroll(adj)
            if frame_clock.get_frame_time() >= self._hold_until:
                self._hold_tick = None
                self._pin_value = None  # settled: back to bottom-distance
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        self._hold_tick = self._thread_scroll.add_tick_callback(tick)

    def _animate_to(self, adj, target: float) -> None:
        """Glide the thread to ``target`` with a short eased animation instead of
        a hard jump — used for the "go to latest" button."""
        if self._scroll_anim is not None:
            self._scroll_anim.pause()
        cb = Adw.CallbackAnimationTarget.new(lambda v: self._set_scroll(adj, v))
        anim = Adw.TimedAnimation.new(
            self._thread_scroll, adj.get_value(), target, 250, cb)
        anim.set_easing(Adw.Easing.EASE_OUT_CUBIC)
        self._scroll_anim = anim
        anim.play()

    def _on_thread_resized(self, adj) -> None:
        # Content (or a late-loading image) changed the height.
        self._reassert_scroll(adj)

    def _reassert_scroll(self, adj) -> None:
        """Re-apply the pin after a height change: bottom when following the
        conversation, else the held top edge (growth below the viewport) or
        the distance from the bottom (growth above it — older history)."""
        if self._autoscroll:
            self._set_scroll(adj, adj.get_upper() - adj.get_page_size())
        elif self._pin_value is not None:
            value = min(self._pin_value, adj.get_upper() - adj.get_page_size())
            self._set_scroll(adj, max(0, value))
            self._anchor_bottom = adj.get_upper() - self._pin_value
        elif self._anchor_bottom is not None:
            # Scrolled up: keep the user where they were by holding the same
            # distance from the bottom on EVERY size change (older messages
            # prepended above, late images, etc.) — so orientation never shifts.
            self._set_scroll(adj, max(0, adj.get_upper() - self._anchor_bottom))

    def _on_thread_scrolled(self, adj) -> None:
        # Any scroll input (wheel, trackpad, scrollbar drag, keyboard) lands
        # here. We ignore our own programmatic moves; for a genuine user scroll
        # we derive the pinned/scrolled-up state from the position so every input
        # method behaves identically.
        if self._adjusting:
            return
        near_bottom = (adj.get_value()
                       >= adj.get_upper() - adj.get_page_size() - self._BOTTOM_SLACK)
        self._pin_value = None  # the user moved: their position is the anchor
        if near_bottom and self._unseen:
            self._set_unseen(0)  # they scrolled down to the new messages
        self._autoscroll = near_bottom
        self._anchor_bottom = (None if near_bottom
                               else max(0, adj.get_upper() - adj.get_value()))
        self._to_bottom_btn.set_visible(not near_bottom)
        # Near the top → pull older messages automatically (no button).
        if not near_bottom and adj.get_value() <= 120:
            self._load_older()

    # -- bubble entrance animation ----------------------------------------
    def _animate_in(self, widget) -> None:
        """Fade a freshly-arrived bubble in. The CSS class carries a one-shot
        opacity animation; we drop it afterwards so a later in-place rebuild of
        the same message doesn't replay it."""
        widget.add_css_class("cloudy-bubble-new")
        GLib.timeout_add(260, lambda: (widget.remove_css_class("cloudy-bubble-new"),
                                       False)[1])

    @staticmethod
    def _status_glyph(state):
        """(icon, tooltip) for a message delivery status: a clock while sending,
        a check once sent. We don't show a 'Seen' state — the Graph chat API
        exposes no read receipt for the other party, so it can't be known
        (only Teams' private service has it); claiming it would be misleading.
        Icon names are present in both the GTK built-in resource and Adwaita."""
        return {
            "sending": ("content-loading-symbolic", _("Sending…")),
            "sent": ("object-select-symbolic", _("Sent")),
        }.get(state, ("object-select-symbolic", _("Sent")))

    def _set_status(self, outer, state: str) -> None:
        """Flip an existing bubble's status glyph in place (no rebuild)."""
        icon = getattr(outer, "_status_icon", None)
        if icon is None:
            return
        icon_name, tip = self._status_glyph(state)
        icon.set_from_icon_name(icon_name)
        icon.set_tooltip_text(tip)

    def _apply_status(self, messages) -> None:
        """Show a single delivery indicator on ONLY my most-recent message
        (Teams-style — not a check on every line): a clock while the optimistic
        echo is un-acked, a check once sent. All other status icons are hidden.
        Pure icon visibility — no rebuild."""
        # Hide every status icon first (one will be re-shown below).
        widgets = list(self._bubble_widgets.values())
        opt = self._optimistic
        echo = None
        if (opt is not None and opt.get("chat_id") == self._chat_id
                and opt["widget"].get_parent() is self._thread):
            echo = opt["widget"]
            widgets.append(echo)
        for w in widgets:
            icon = getattr(w, "_status_icon", None)
            if icon is not None:
                icon.set_visible(False)

        # An un-acked echo is by definition my newest message: it keeps the
        # clock. (A poll re-render while a send was in flight used to hide it
        # and put a "Sent" check on the previous message instead.)
        if echo is not None and getattr(echo, "_status_icon", None) is not None:
            self._set_status(echo, "sending")
            echo._status_icon.set_visible(True)
            return
        mine = [m for m in messages if m.get("is_mine") and m.get("id")]
        if not mine:
            return
        widget = self._bubble_widgets.get(mine[-1]["id"])
        icon = getattr(widget, "_status_icon", None)
        if icon is None:
            return
        self._set_status(widget, "sent")
        icon.set_visible(True)

    def _reply_quote(self, reply) -> Gtk.Widget:
        """A compact quote of the message being replied to: an accent bar, the
        author and a one-line snippet. Clicking it scrolls to the original."""
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.add_css_class("cloudy-reply-quote")
        bar = Gtk.Box()
        bar.add_css_class("cloudy-reply-bar")
        box.append(bar)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0,
                        hexpand=True)
        who = (reply.get("from") or "").strip() or _("Message")
        wlbl = Gtk.Label(label=who, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        wlbl.add_css_class("caption-heading")
        inner.append(wlbl)
        snippet = (reply.get("text") or _("(image)")).replace("\n", " ").strip()
        slbl = Gtk.Label(label=snippet[:120], xalign=0, wrap=False,
                         ellipsize=Pango.EllipsizeMode.END)
        slbl.add_css_class("caption")
        slbl.add_css_class("dim-label")
        inner.append(slbl)
        box.append(inner)
        rid = reply.get("id")
        if rid:
            box.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
            tap = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
            # Claim the sequence so the click doesn't also toggle the bubble's
            # own primary-click (selection) handler.
            tap.connect("pressed", lambda g, *_a: g.set_state(
                Gtk.EventSequenceState.CLAIMED))
            tap.connect("released", lambda *_a: self._scroll_to_message(rid))
            box.add_controller(tap)
        return box

    def _forward_quote(self, forward) -> Gtk.Widget:
        """A quote of a forwarded message: a "↪ Forwarded" header with the
        original sender, then a snippet of the original text. Reuses the reply
        quote's accent-bar styling."""
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.add_css_class("cloudy-reply-quote")
        bar = Gtk.Box()
        bar.add_css_class("cloudy-reply-bar")
        box.append(bar)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0,
                        hexpand=True)
        who = (forward.get("from") or "").strip()
        header = _("Forwarded from %s") % who if who else _("Forwarded message")
        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        icon = Gtk.Image.new_from_icon_name("mail-forward-symbolic")
        icon.set_pixel_size(12)
        icon.add_css_class("dim-label")
        hbox.append(icon)
        hlbl = Gtk.Label(label=header, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        hlbl.add_css_class("caption-heading")
        hbox.append(hlbl)
        inner.append(hbox)
        snippet = (forward.get("text") or _("(no preview)")).replace("\n", " ").strip()
        slbl = Gtk.Label(label=snippet[:200], xalign=0, wrap=True,
                         wrap_mode=Pango.WrapMode.WORD_CHAR,
                         ellipsize=Pango.EllipsizeMode.END, lines=3)
        slbl.add_css_class("caption")
        slbl.add_css_class("dim-label")
        inner.append(slbl)
        box.append(inner)
        # Click the quote to jump to the original message in the chat it was
        # forwarded from (opening that chat first if it's a different one).
        if forward.get("id"):
            box.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
            tap = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
            tap.connect("pressed", lambda g, *_a: g.set_state(
                Gtk.EventSequenceState.CLAIMED))
            tap.connect("released", lambda *_a: self._open_forward_source(forward))
            box.add_controller(tap)
        return box

    def _open_forward_source(self, forward) -> None:
        """Jump to the message a forward came from. If it lives in another chat,
        open that chat first, then scroll to (and flash) the original message
        once its messages load."""
        mid = forward.get("id")
        cid = forward.get("chat_id")
        if not mid:
            return
        if cid and cid != self._chat_id:
            # open_chat resets these; set them *after* so the load completion
            # knows to scroll there and, if the chat is inaccessible (a forward
            # from a conversation we're not in → Graph 403), bounce back here
            # instead of stranding the user on the error page.
            prev = self._chat_id
            self.open_chat(cid)
            self._pending_scroll_mid = mid
            self._forward_return_to = prev
        else:
            self._scroll_to_message(mid)

    def _scroll_to_message(self, mid) -> None:
        """Scroll the thread to a specific message and flash it. If it isn't
        loaded yet (it's older than what's on screen), nudge the user to load
        older history rather than jumping nowhere."""
        widget = self._bubble_widgets.get(mid)
        if widget is None or widget.get_parent() is not self._thread:
            self._window.add_toast(
                _("That message isn't loaded yet — scroll up to load older messages."))
            return
        ok, point = widget.compute_point(self._thread, Graphene.Point().init(0, 0))
        if not ok:
            return
        adj = self._thread_scroll.get_vadjustment()
        target = max(0.0, min(point.y - 24,
                              adj.get_upper() - adj.get_page_size()))
        self._autoscroll = False
        self._pin_value = None
        self._anchor_bottom = adj.get_upper() - target
        self._to_bottom_btn.set_visible(True)
        self._set_scroll(adj, target)
        flash = getattr(widget, "_bubble", widget)
        flash.add_css_class("cloudy-bubble-flash")
        GLib.timeout_add(1300, lambda: (
            flash.remove_css_class("cloudy-bubble-flash"), False)[1])

    def _bubble(self, msg) -> Gtk.Widget:
        # System events (member added/removed/left, rename, calls) render as a
        # centered dim status line — like Teams — with no bubble, menu or
        # selection. Deleted messages keep a placeholder instead of vanishing.
        if msg.get("system"):
            return self._system_row(msg)
        if msg.get("deleted"):
            return self._deleted_row(msg)
        mine = bool(msg.get("is_mine"))
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        outer.set_halign(Gtk.Align.END if mine else Gtk.Align.START)
        # A vertical column holds the bubble and, below it, the reaction pills —
        # so reactions hang off the bottom of the message (Teams-style) instead
        # of sitting inside the bubble body.
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        bubble.add_css_class("cloudy-bubble")
        if msg.get("id") in self._selected_msgs:
            bubble.add_css_class("cloudy-selected")
        if mine:
            bubble.add_css_class("mine")
        else:
            sender = (msg.get("from", "") or "").strip()
            if sender:
                lbl = Gtk.Label(label=sender, xalign=0, wrap=True)
                lbl.add_css_class("caption-heading")
                bubble.append(lbl)

        # Teams' "Important!" / "Urgent!" flag on the message.
        importance = msg.get("importance") or ""
        if importance in ("high", "urgent"):
            flag = Gtk.Label(label=_("URGENT!") if importance == "urgent"
                             else _("IMPORTANT!"), xalign=0)
            flag.add_css_class("caption-heading")
            flag.add_css_class("error" if importance == "urgent" else "warning")
            bubble.append(flag)

        # A replied-to message renders as a clickable quote above the body —
        # click it to jump to (and flash) the original message.
        reply = msg.get("reply_to")
        if reply and (reply.get("text") or reply.get("from")):
            bubble.append(self._reply_quote(reply))

        # A forwarded message renders its embedded original as a labelled quote,
        # so it's readable instead of collapsing to a bare "attachment" chip.
        forward = msg.get("forward")
        if forward:
            bubble.append(self._forward_quote(forward))

        text = (msg.get("text", "") or "").strip()
        markup = (msg.get("markup", "") or "").strip()
        if text or markup:
            # Not selectable: a selectable GtkLabel shows its OWN right-click
            # context menu, which would pop up alongside ours. "Copy text" in our
            # menu covers copying.
            body = Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=48)
            body.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            if not markup:
                markup = self._linkify_markup(text)  # bare URLs → clickable
            if markup and self._valid_markup(markup):
                body.set_markup(markup)
                body.connect("activate-link", self._on_link_activated)
            bubble.append(body)

        # Images are gathered first so several in one message lay out as a
        # wrapping gallery (flex/grid) rather than a tall vertical stack; other
        # attachments stay as chips below.
        images: list[Gtk.Widget] = []
        others: list[Gtk.Widget] = []
        for att in msg.get("attachments", []) or []:
            is_image = (att.get("content_type") or "").lower().startswith("image")
            kind = att.get("kind") or ("image" if is_image else "file")
            if att.get("data") is not None and is_image:
                local = self._local_image_widget(att)  # optimistic echo, no fetch
                if local is not None:
                    images.append(local)
            elif kind == "image" and att.get("url"):
                images.append(self._image_widget(att))
            elif kind == "file" and is_image and att.get("ref") and att.get("url"):
                # A picture shared as a OneDrive file: preview it inline (via
                # its thumbnail) and keep the file chip for open/download.
                images.append(self._image_widget(att))
                others.append(self._received_file_chip(att))
            elif kind == "code":
                others.append(self._code_widget(att))
            elif kind == "card":
                others.append(self._card_widget(att))
            else:
                others.append(self._received_file_chip(att))
        if len(images) == 1:
            bubble.append(images[0])
        elif images:
            gallery = Adw.WrapBox(child_spacing=4, line_spacing=4)
            for img in images:
                gallery.append(img)
            bubble.append(gallery)
        for chip in others:
            bubble.append(chip)

        # Footer: timestamp and, on my own messages, a delivery status glyph.
        # The icon is built once but kept hidden here — _apply_status reveals it
        # on ONLY my most-recent message (Teams shows a single indicator at the
        # bottom, not a check on every line) and picks clock/check/eye.
        outer._status_icon = None  # type: ignore[attr-defined]
        if msg.get("sent") or mine:
            foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                           halign=Gtk.Align.END if mine else Gtk.Align.START,
                           margin_top=2, margin_start=4, margin_end=4)
            if msg.get("sent"):
                when = Gtk.Label(label=relative_time(msg["sent"]),
                                 xalign=1 if mine else 0)
                when.add_css_class("dim-label")
                when.add_css_class("caption")
                foot.append(when)
                if msg.get("edited"):
                    # Teams-style subtle edit marker beside the timestamp
                    # (system rows/tombstones never set `edited`).
                    edited = Gtk.Label(label=_("(edited)"),
                                       xalign=1 if mine else 0)
                    edited.add_css_class("dim-label")
                    edited.add_css_class("caption")
                    foot.append(edited)
            if mine:
                sic = Gtk.Image.new_from_icon_name("object-select-symbolic")
                sic.set_pixel_size(12)
                sic.add_css_class("dim-label")
                sic.set_visible(False)
                foot.append(sic)
                outer._status_icon = sic  # type: ignore[attr-defined]
            bubble.append(foot)
        col.append(bubble)

        # Reactions as pills hanging below the bubble (not inside it), aligned to
        # the bubble's side, with a little inset so they don't touch the edge.
        reactions = msg.get("reactions") or []
        if reactions:
            rbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4,
                           halign=Gtk.Align.END if mine else Gtk.Align.START,
                           margin_start=8, margin_end=8)
            rbox.add_css_class("cloudy-reactions")
            for r in reactions:
                rbox.append(self._reaction_pill(msg, r))
            col.append(rbox)
        outer.append(col)

        # Right-click a message → its actions popover (reactions + Reply/Forward/
        # Copy/Download/Edit/Delete). As a popover it positions itself above or
        # below the bubble, so it never covers the message text.
        menu = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        menu.connect("pressed",
                     lambda _g, _n, x, y: self._show_actions(msg, bubble, x, y))
        bubble.add_controller(menu)
        # Left-click: toggles selection in select mode; Shift+click enters it.
        tap = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        tap.connect("pressed", lambda g, _n, _x, _y: self._on_bubble_primary(msg, g))
        bubble.add_controller(tap)
        outer._bubble = bubble  # the styled inner box (for the jump-to flash)
        return outer

    @staticmethod
    def _system_row(msg) -> Gtk.Widget:
        """A centered "X added Y" / "Call ended" status line (no bubble, no
        context menu — it's not a message anyone can reply to or delete)."""
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                        halign=Gtk.Align.CENTER,
                        margin_top=4, margin_bottom=4)
        icon = Gtk.Image.new_from_icon_name("system-users-symbolic")
        icon.set_pixel_size(12)
        icon.add_css_class("dim-label")
        outer.append(icon)
        lbl = Gtk.Label(label=msg.get("text", ""), wrap=True,
                        justify=Gtk.Justification.CENTER,
                        max_width_chars=70)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lbl.add_css_class("dim-label")
        lbl.add_css_class("caption")
        outer.append(lbl)
        outer._bubble = lbl  # jump-to flash target parity with real bubbles
        return outer

    def _deleted_row(self, msg) -> Gtk.Widget:
        """The tombstone for a deleted message: keeps the thread position (so
        history doesn't silently reshuffle) but offers no actions."""
        mine = bool(msg.get("is_mine"))
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        outer.set_halign(Gtk.Align.END if mine else Gtk.Align.START)
        bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        bubble.add_css_class("cloudy-bubble")
        if mine:
            bubble.add_css_class("mine")
        sender = (msg.get("from", "") or "").strip()
        who = _("You") if mine else (sender or _("Someone"))
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup("<i>%s</i>" % GLib.markup_escape_text(
            _("%s deleted this message") % who))
        lbl.add_css_class("dim-label")
        lbl.add_css_class("caption")
        bubble.append(lbl)
        outer.append(bubble)
        outer._bubble = bubble
        return outer

    def _reaction_pill(self, msg, r) -> Gtk.Widget:
        """One reaction under a bubble: emoji (+ count), highlighted when it
        includes mine, names on hover, click to add/remove mine (Teams)."""
        label = f"{r['emoji']} {r['count']}" if r.get("count", 0) > 1 else r["emoji"]
        chip = Gtk.Label(label=label)
        chip.add_css_class("cloudy-reaction")
        if r.get("mine"):
            chip.add_css_class("mine")
        names = self._reaction_names(r)
        if not self._supports_rich():
            if names:
                chip.set_tooltip_text(names)
            return chip
        btn = Gtk.Button(child=chip, has_frame=False, valign=Gtk.Align.CENTER)
        btn.add_css_class("flat")
        btn.add_css_class("cloudy-reaction-btn")
        tip = names or ""
        action = _("Click to remove your reaction") if r.get("mine") else \
            _("Click to react with %s") % r["emoji"]
        btn.set_tooltip_text(f"{tip}\n{action}".strip())
        btn.connect("clicked", lambda *_a: self._react(msg, r["emoji"]))
        return btn

    _GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}$")

    def _reaction_names(self, r) -> str:
        """Who reacted, by name where the chat roster knows their id ("You"
        for ours); ids the roster can't name are summed up as "N others"."""
        by_id = {m.get("id"): m.get("name") for m in self._chat_members}
        names = [_("You")] if r.get("mine") else []
        unknown = 0
        for u in r.get("users") or []:
            name = by_id.get(u) or ("" if self._GUID.match(u or "") else u)
            if not name:
                unknown += 1
            elif name not in names:
                names.append(name)
        if unknown:
            names.append(ngettext("%d other", "%d others", unknown) % unknown)
        return ", ".join(names)

    # -- multi-select mode ------------------------------------------------
    def _build_select_bar(self) -> Gtk.Widget:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                      margin_top=6, margin_bottom=6, margin_start=10, margin_end=10,
                      visible=False)
        self._select_count = Gtk.Label(xalign=0, hexpand=True)
        self._select_count.add_css_class("caption-heading")
        bar.append(self._select_count)
        for icon, tip, fn, cls in (
            ("mail-forward-symbolic", _("Forward"), self._forward_selected, None),
            ("edit-copy-symbolic", _("Copy"), self._copy_selected, None),
            ("user-trash-symbolic", _("Delete"), self._delete_selected, "error"),
            ("window-close-symbolic", _("Cancel"), self._exit_select_mode, None),
        ):
            b = Gtk.Button(icon_name=icon, tooltip_text=tip)
            b.add_css_class("flat")
            if cls:
                b.add_css_class(cls)
            b.connect("clicked", lambda _b, f=fn: f())
            bar.append(b)
        return bar

    def _on_bubble_primary(self, msg, gesture) -> None:
        shift = bool(gesture.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK)
        if self._select_mode:
            self._toggle_select(msg)
        elif shift:
            self._enter_select_mode(msg)

    def _enter_select_mode(self, msg=None) -> None:
        self._select_mode = True
        self._select_bar.set_visible(True)
        if msg is not None and msg.get("id"):
            self._selected_msgs[msg["id"]] = msg
            self._mark_selected(msg["id"], True)
        self._update_select_bar()

    def _exit_select_mode(self) -> None:
        ids = list(self._selected_msgs.keys())
        self._select_mode = False
        self._selected_msgs = {}
        self._select_bar.set_visible(False)
        for mid in ids:
            self._mark_selected(mid, False)

    def _toggle_select(self, msg) -> None:
        mid = msg.get("id")
        if not mid:
            return
        on = mid not in self._selected_msgs
        if on:
            self._selected_msgs[mid] = msg
        else:
            del self._selected_msgs[mid]
        self._mark_selected(mid, on)
        if not self._selected_msgs:
            self._exit_select_mode()
        else:
            self._update_select_bar()

    def _mark_selected(self, mid, on: bool) -> None:
        """Toggle a bubble's selection ring in place. (Rebuilding the bubble
        from the cache instead silently did nothing once the cache entry was
        evicted, leaving a ring stuck on after leaving select mode.)"""
        widget = self._bubble_widgets.get(mid)
        inner = getattr(widget, "_bubble", None)
        if inner is None:
            return
        if on:
            inner.add_css_class("cloudy-selected")
        else:
            inner.remove_css_class("cloudy-selected")

    def _update_select_bar(self) -> None:
        self._select_count.set_text(_("%d selected") % len(self._selected_msgs))

    def _selected_in_order(self) -> list:
        # Thread order when the cache has it; the picked dicts otherwise.
        msgs = [m for m in self._cached_messages(self._chat_id)
                if m.get("id") in self._selected_msgs]
        return msgs or list(self._selected_msgs.values())

    def _forward_selected(self) -> None:
        body = self._forward_body(self._selected_in_order())
        self._exit_select_mode()
        self._open_new_chat(body=body)

    def _copy_selected(self) -> None:
        body = "\n".join(t for t in
                         ((m.get("text") or "").strip() for m in self._selected_in_order())
                         if t)
        if body:
            self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(body))
            self._window.add_toast(_("Copied"))
        self._exit_select_mode()

    def _delete_selected(self) -> None:
        mine = [m for m in self._selected_in_order() if m.get("is_mine")]
        if not mine:
            self._window.add_toast(_("Only your own messages can be deleted"))
            return
        n = len(mine)
        heading = (ngettext("Delete %d Message?", "Delete %d Messages?", n) % n
                   if n > 1 else _("Delete Message?"))
        dialog = Adw.AlertDialog(
            heading=heading,
            body=_("Everyone in the chat will see that it was deleted."))
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_d, response):
            if response != "delete":
                return
            self._exit_select_mode()
            for m in mine:
                self._delete_msg(m, None)

        dialog.connect("response", on_response)
        dialog.present(self._window)

    # -- per-message actions popover --------------------------------------
    def _reaction_popover(self, msg, outer=None) -> Gtk.Popover:
        """The full emoji set (searchable, with recents) — Teams accepts any
        Unicode emoji as a reaction."""
        chooser = Gtk.EmojiChooser()
        # Close the actions menu this picker hangs off as well — it used to
        # stay open after the reaction was already sent.
        chooser.connect("emoji-picked", lambda _c, e: (
            outer.popdown() if outer else None, self._react(msg, e)))
        return chooser

    @staticmethod
    def _valid_markup(markup: str) -> bool:
        # GtkLabel accepts <a href> but Pango's own parser doesn't, so validate
        # with links mapped to <span> (same nesting) before trusting set_markup.
        test = re.sub(r'(?i)<a\s+href="[^"]*">', "<span>", markup)
        test = re.sub(r"(?i)</a>", "</span>", test)
        try:
            Pango.parse_markup(test, -1, "\x00")
            return True
        except GLib.GError:
            return False

    def _on_link_activated(self, _label, uri) -> bool:
        self._window.open_uri(uri)
        return True

    _THUMB_MAX = 240  # longest edge of an inline image thumbnail (px)

    @staticmethod
    def _image_for_send(data: bytes, max_edge: int = 1280) -> tuple:
        """Re-encode an outgoing image to a bounded-size PNG for Graph
        hostedContents. Graph rejects oversized or exotic-format inline images
        with a 'Provided payload is invalid' 400 (hit when sending more than one
        full-resolution screenshot at once), so normalise every image to a
        downscaled PNG — a format Graph always accepts, small enough to keep the
        whole message under the per-message size limit. Falls back to the
        original bytes if re-encoding fails for any reason."""
        try:
            return shrink_image_bytes(data, max_edge), "image/png"
        except Exception:  # noqa: BLE001 - never let a re-encode block a send
            return data, "image/png"

    def _image_widget(self, att) -> Gtk.Widget:
        """A small thumbnail that lazily downloads the (auth-gated) image.

        Decoded thumbnails are cached per-view by URL, so a full thread rebuild
        (reconciling an optimistic send, an edit, etc.) reuses the already-decoded
        image instantly instead of re-downloading every picture in the thread."""
        url = att["url"]
        name = self._attachment_filename(att)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        cached = self._image_cache.get(url)
        if cached is not None:
            texture, data, frames = cached
            pic = self._picture_for(texture, data, name)
            box.append(pic)
            if frames:
                self._animate_picture(pic, frames)
            return box

        placeholder = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        placeholder.append(Gtk.Image.new_from_icon_name("image-x-generic-symbolic"))
        placeholder.append(Gtk.Label(label=_("Loading image…")))
        box.append(placeholder)
        chat_id = self._chat_id

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            data = self._fetch_image_bytes(client, att)
            # Decode/scale off the GTK thread — Pillow is thread-safe; GDK is not.
            png = shrink_image_bytes(data, self._THUMB_MAX)
            frames = self._gif_frames(data, self._THUMB_MAX)
            return data, png, frames

        def done(result, error):
            if error or not result:
                placeholder.get_last_child().set_text(
                    _("Image unavailable") if error else _("Image"))
                placeholder.set_tooltip_text(str(error) if error else None)
                return False
            data, png, frames = result
            try:
                texture = texture_from_png_bytes(png)
                textures = [(texture_from_png_bytes(f), d) for f, d in frames or []]
            except Exception as exc:  # noqa: BLE001 - undecodable payload → keep label
                placeholder.get_last_child().set_text(_("Image"))
                placeholder.set_tooltip_text(str(exc))
                return False
            if chat_id != self._chat_id:
                # Landed after a chat switch: don't seed the new chat's image
                # cache with it, or yank the new thread's scroll position.
                return False
            self._image_cache[url] = (texture, data, textures)
            if box.get_root() is None:
                return False  # bubble torn down meanwhile (thread rebuilt)
            box.remove(placeholder)
            pic = self._picture_for(texture, data, name)
            box.append(pic)
            if textures:
                self._animate_picture(pic, textures)
            # The image just grew the thread's height. Re-assert the scroll
            # position for a few frames: pinned-to-bottom snaps to the newest
            # message (the usual reason the view lands just short of the bottom
            # on open), and a scrolled-up/anchored view (e.g. after loading older
            # history) holds steady instead of lurching as the image lands.
            self._after_growth(box)
            return False

        run_async(work, done)
        return box

    def _after_growth(self, widget) -> None:
        """``widget`` (an image/snippet that just loaded) grew the thread:
        follow the bottom when pinned; otherwise keep what's on screen still —
        holding the top edge when it grew below the viewport top, the
        distance from the bottom when it grew above it."""
        if self._autoscroll:
            self._scroll_to_bottom()
            return
        adj = self._thread_scroll.get_vadjustment()
        ok, point = widget.compute_point(self._thread, Graphene.Point().init(0, 0))
        if ok and point.y >= adj.get_value():
            self._pin_value = adj.get_value()
        else:
            self._pin_value = None
            self._anchor_bottom = adj.get_upper() - adj.get_value()
        self._hold_position()

    @staticmethod
    def _fetch_image_bytes(client, att) -> bytes:
        """Bytes for an inline image. A OneDrive/SharePoint reference needs the
        ``/shares`` API (its URL wants a SharePoint session): its thumbnail
        when available — a full-size photo is wasted on a 240px preview —
        else the file itself."""
        url = att["url"]
        if att.get("ref") and hasattr(client, "download_chat_file"):
            try:
                return client.chat_file_thumbnail(url)
            except Exception:  # noqa: BLE001 - no thumbnail → full download
                return client.download_chat_file(url)
        return client.fetch_bytes(url)

    @staticmethod
    def _fetch_attachment_bytes(client, att) -> bytes:
        """The full file behind an attachment (Download / Save)."""
        if att.get("ref") and hasattr(client, "download_chat_file"):
            return client.download_chat_file(att["url"])
        return client.fetch_bytes(att["url"])

    _GIF_MAX_FRAMES = 48

    @classmethod
    def _gif_frames(cls, data: bytes, max_edge: int):
        """Downscaled PNG frames + durations (ms) of an animated GIF, or
        ``None`` for anything else. GtkPicture only paints a GIF's first
        frame, so animation is driven by hand. Long GIFs are sampled down to
        ``_GIF_MAX_FRAMES`` (durations stretched to keep the speed)."""
        if not data or data[:4] != b"GIF8":
            return None
        try:
            import io

            from PIL import Image, ImageSequence

            img = Image.open(io.BytesIO(data))
            if not getattr(img, "is_animated", False):
                return None
            total = getattr(img, "n_frames", 1)
            step = max(1, -(-total // cls._GIF_MAX_FRAMES))  # ceil division
            out = []
            for i, frame in enumerate(ImageSequence.Iterator(img)):
                if i % step:
                    continue
                duration = max(20, int(frame.info.get("duration") or 100)) * step
                rgba = frame.convert("RGBA")
                rgba.thumbnail((max_edge, max_edge))
                buf = io.BytesIO()
                rgba.save(buf, format="PNG")
                out.append((buf.getvalue(), duration))
            return out if len(out) > 1 else None
        except Exception:  # noqa: BLE001 - a broken GIF still shows frame one
            return None

    def _animate_picture(self, pic, frames) -> None:
        """Cycle ``frames`` ([(texture, ms)]) on ``pic`` until it leaves the
        widget tree (thread rebuilt / chat switched)."""
        state = {"i": 0}

        def step() -> bool:
            if pic.get_root() is None:
                return False  # torn down — stop for good
            if not pic.get_mapped():
                GLib.timeout_add(500, step)  # tab hidden: idle cheaply
                return False
            state["i"] = (state["i"] + 1) % len(frames)
            texture, ms = frames[state["i"]]
            pic.set_paintable(texture)
            GLib.timeout_add(ms, step)
            return False

        GLib.timeout_add(frames[0][1], step)

    # -- received files, code snippets and cards --------------------------
    @staticmethod
    def _human_size(size: int) -> str:
        return GLib.format_size(size) if size else ""

    def _received_file_chip(self, att) -> Gtk.Widget:
        """A Teams-style file card: type icon, name, "type · size" subtitle,
        click to open (browser for OneDrive/SharePoint links), a Download
        button for anything fetchable. Sizes of reference files are looked up
        lazily (one cached Graph call per file)."""
        name = att.get("name") or _("Attachment")
        mime = att.get("content_type") or "application/octet-stream"
        if "/" not in mime:
            mime = Gio.content_type_guess(name, None)[0] or "application/octet-stream"
        gtype = Gio.content_type_from_mime_type(mime) or mime
        card = Gtk.Box(spacing=4, halign=Gtk.Align.START)
        card.add_css_class("cloudy-file-chip")
        card._attachment = att  # type: ignore[attr-defined]

        open_btn = Gtk.Button(has_frame=False)
        open_btn.add_css_class("flat")
        row = Gtk.Box(spacing=10, margin_top=2, margin_bottom=2)
        icon = Gtk.Image.new_from_gicon(Gio.content_type_get_icon(gtype))
        icon.set_pixel_size(32)
        row.append(icon)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        title = Gtk.Label(label=name, xalign=0, max_width_chars=30,
                          ellipsize=Pango.EllipsizeMode.MIDDLE)
        col.append(title)
        desc = Gio.content_type_get_description(gtype) or ""
        sub = Gtk.Label(label=desc, xalign=0, max_width_chars=30,
                        ellipsize=Pango.EllipsizeMode.END)
        sub.add_css_class("caption")
        sub.add_css_class("dim-label")
        col.append(sub)
        row.append(col)
        open_btn.set_child(row)
        open_url = att.get("open_url") or (
            att.get("url") if (att.get("url") or "").startswith("http")
            and not self._needs_token(att.get("url")) else "")
        fetchable = bool(att.get("url"))
        if open_url:
            open_btn.set_tooltip_text(_("Open %s") % name)
            open_btn.connect("clicked", lambda *_a: self._window.open_uri(open_url))
        elif fetchable:
            open_btn.set_tooltip_text(_("Download %s") % name)
            open_btn.connect("clicked", lambda *_a: self._download_one(att))
        else:
            open_btn.set_sensitive(False)  # an echo still uploading
        card.append(open_btn)
        if fetchable:
            dl = Gtk.Button(icon_name="folder-download-symbolic",
                            valign=Gtk.Align.CENTER, tooltip_text=_("Download"))
            dl.add_css_class("flat")
            dl.add_css_class("circular")
            dl.connect("clicked", lambda *_a: self._download_one(att))
            card.append(dl)
        if att.get("ref") and fetchable:
            self._fill_file_info(att["url"], sub, desc)
        return card

    @staticmethod
    def _needs_token(url: str) -> bool:
        """An API URL (auth-gated) rather than a page a browser can open."""
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
        return host.endswith("graph.microsoft.com") or host.endswith("googleapis.com")

    def _fill_file_info(self, url: str, label, desc: str) -> None:
        def show(info) -> None:
            size = self._human_size((info or {}).get("size") or 0)
            label.set_text(" · ".join(p for p in (desc, size) if p))

        if url in self._file_info:
            show(self._file_info[url])
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            if not hasattr(client, "chat_file_info"):
                return None
            return client.chat_file_info(url)

        def done(info, error) -> bool:
            if error or not info:
                return False  # no access / deleted: keep the type label
            self._file_info[url] = info
            if label.get_root() is not None:
                show(info)
            return False

        run_async(work, done)

    def _code_widget(self, att) -> Gtk.Widget:
        """A Teams code snippet: language header + monospaced body (fetched
        from its hosted content), with a Copy button."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.add_css_class("cloudy-code-block")
        head = Gtk.Box(spacing=6)
        lang = Gtk.Label(label=att.get("language") or _("Code"), xalign=0,
                         hexpand=True)
        lang.add_css_class("caption-heading")
        head.append(lang)
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text=_("Copy code"),
                          sensitive=False)
        copy.add_css_class("flat")
        head.append(copy)
        box.append(head)
        body = Gtk.Label(label=_("Loading snippet…"), xalign=0, wrap=True,
                         wrap_mode=Pango.WrapMode.CHAR, max_width_chars=60)
        body.add_css_class("monospace")
        box.append(body)
        url = att.get("url")
        if not url:
            body.set_text(_("(snippet unavailable)"))
            return box

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.fetch_bytes(url).decode("utf-8", errors="replace")

        def done(code, error) -> bool:
            if error or code is None:
                body.set_text(_("(snippet unavailable)"))
                return False
            lines = code.splitlines()
            shown = "\n".join(lines[:40])
            if len(lines) > 40:
                shown += "\n…"
            body.set_text(shown)
            copy.set_sensitive(True)
            copy.connect("clicked", lambda *_a: (
                self.get_clipboard().set_content(
                    Gdk.ContentProvider.new_for_value(code)),
                self._window.add_toast(_("Copied"))))
            if body.get_root() is not None:
                self._after_growth(box)
            return False

        run_async(work, done)
        return box

    def _card_widget(self, att) -> Gtk.Widget:
        """A readable fallback for an Adaptive/hero/connector card: title,
        text, facts and its open-URL buttons. Bot actions (submit/execute)
        go to the bot's service and can't be driven from a delegated client."""
        card = att.get("card") or {}
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.add_css_class("cloudy-chat-card")
        if card.get("title"):
            t = Gtk.Label(label=card["title"], xalign=0, wrap=True,
                          max_width_chars=48)
            t.add_css_class("heading")
            box.append(t)
        if card.get("text"):
            box.append(Gtk.Label(label=card["text"], xalign=0, wrap=True,
                                 wrap_mode=Pango.WrapMode.WORD_CHAR,
                                 max_width_chars=48))
        facts = card.get("facts") or []
        if facts:
            grid = Gtk.Grid(column_spacing=12, row_spacing=2)
            for i, (k, v) in enumerate(facts[:12]):
                kl = Gtk.Label(label=k, xalign=0, valign=Gtk.Align.START)
                kl.add_css_class("dim-label")
                grid.attach(kl, 0, i, 1, 1)
                grid.attach(Gtk.Label(label=v, xalign=0, wrap=True,
                                      max_width_chars=36), 1, i, 1, 1)
            box.append(grid)
        buttons = card.get("buttons") or []
        if buttons:
            bbox = Gtk.Box(spacing=6, margin_top=2)
            for b in buttons:
                btn = Gtk.Button(label=b.get("title") or _("Open"))
                btn.add_css_class("pill")
                btn.connect("clicked", lambda *_a, u=b["url"]: self._window.open_uri(u))
                bbox.append(btn)
            box.append(bbox)
        return box

    def _local_image_widget(self, att) -> Gtk.Widget | None:
        """Render an already-in-memory image (an optimistic echo of a just-sent
        attachment) directly — no download, so it shows the instant you hit
        Send."""
        data = att.get("data")
        try:
            png = shrink_image_bytes(data, self._THUMB_MAX)
            texture = texture_from_png_bytes(png)
        except Exception:  # noqa: BLE001 - undecodable → skip the thumbnail
            return None
        return self._picture_for(texture, data, att.get("name") or "image")

    def _picture_for(self, texture, data: bytes, name: str) -> Gtk.Picture:
        """Build a click-to-open Picture pinned to a decoded thumbnail texture."""
        # Pin the picture to the (downscaled) texture's size and DON'T let it
        # shrink — otherwise GtkPicture collapses to 0×0 inside the bubble and
        # the image is fetched but invisible ("loads then disappears").
        pic = Gtk.Picture.new_for_paintable(texture)
        pic.set_can_shrink(False)
        pic.set_halign(Gtk.Align.START)
        pic.add_css_class("cloudy-bubble-image")
        pic.set_size_request(texture.get_width(), texture.get_height())
        # Click → open the full-resolution image in a viewer (we kept the
        # original bytes, so no second download).
        pic.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
        tap = Gtk.GestureClick()
        tap.connect("released", lambda *_a: self._open_image_viewer(data, name))
        pic.add_controller(tap)
        return pic

    # -- image viewer + downloads -----------------------------------------
    def _open_image_viewer(self, data: bytes, name: str = "image") -> None:
        """Open the image in its own draggable, minimizable window."""
        from .media_window import ImageWindow

        ImageWindow(self._window, data, name).present()

    @staticmethod
    def _attachment_filename(att) -> str:
        name = att.get("name") or "attachment"
        if "." not in name:
            ct = (att.get("content_type") or "").lower()
            ext = {"image": "png"}.get(ct) or (ct.split("/")[-1] if "/" in ct else "")
            if ext:
                name = f"{name}.{ext}"
        return name

    def _download_attachments(self, msg) -> None:
        for att in msg.get("attachments", []) or []:
            if att.get("url") and att.get("kind") != "card":
                self._download_one(att)

    def _download_one(self, att) -> None:
        """Fetch one attachment (reference files via Graph ``/shares``) and
        offer a Save dialog."""
        name = self._attachment_filename(att)
        self._window.add_toast(_("Downloading %s…") % name)

        def work():
            from .clients import build_account_client

            client = build_account_client(
                self._window.get_application(), self._account)
            return self._fetch_attachment_bytes(client, att)

        run_async(work, lambda data, err: self._on_downloaded(data, err, name))

    def _on_downloaded(self, data, error, name) -> bool:
        if error or not data:
            self._window.add_toast(_("Couldn't download: %s") % (friendly_error(error) if error else _("no data")))
            return False
        self._save_bytes(data, name)
        return False

    def _save_bytes(self, data: bytes, name: str, parent=None) -> None:
        dialog = Gtk.FileDialog(title=_("Save"), initial_name=name)
        folder = local_initial_folder()
        if folder is not None:
            dialog.set_initial_folder(folder)
        dialog.save(parent or self._window, None,
                    lambda d, r: self._on_save_chosen(d, r, data))

    def _on_save_chosen(self, dialog, result, data) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return  # cancelled
        if gfile is None:
            return

        # Write off-thread: the chosen destination can be a FUSE mount, where a
        # synchronous write blocks the GTK loop (forever, on a hung daemon).
        def work():
            gfile.replace_contents(data, None, False,
                                   Gio.FileCreateFlags.NONE, None)
            return True

        run_async(work, lambda _r, err: self._window.add_toast(
            _("Couldn't save: %s") % friendly_error(err) if err else _("Saved")))

    @staticmethod
    def _has_downloadable(msg) -> bool:
        return any(a.get("url") and a.get("kind") != "card"
                   for a in (msg.get("attachments") or []))

    # -- paste an image (Ctrl+V) → stage it in the composer ---------------
    def _on_entry_key(self, _ctrl, keyval, _code, state) -> bool:
        if keyval in (Gdk.KEY_v, Gdk.KEY_V) and (state & Gdk.ModifierType.CONTROL_MASK):
            if self._try_paste_image():
                return True  # consumed; the entry won't also paste text
        return False

    def _supports_rich(self) -> bool:
        """Attachments and reactions exist only on the Teams (Graph) side."""
        return self._account.provider == "microsoft"

    def _try_paste_image(self) -> bool:
        if self._chat_id is None or not self._supports_rich():
            return False  # let the entry paste text as usual
        clipboard = self.get_clipboard()
        formats = clipboard.get_formats()
        chat_id = self._chat_id
        # Files copied in a file manager (Ctrl+C in Nautilus) arrive as a
        # file list — attach them, whatever their type.
        if formats.contain_gtype(Gdk.FileList.__gtype__):
            def on_files(clip, result):
                try:
                    flist = clip.read_value_finish(result)
                except Exception:  # noqa: BLE001 - nothing usable; ignore
                    return
                if flist is not None and chat_id == self._chat_id:
                    self._stage_gfiles(flist.get_files(), chat_id)

            clipboard.read_value_async(Gdk.FileList.__gtype__,
                                       GLib.PRIORITY_DEFAULT, None, on_files)
            return True
        image_mimes = ("image/png", "image/jpeg", "image/bmp", "image/tiff",
                       "image/gif", "image/webp")
        has_image = (formats.contain_gtype(Gdk.Texture.__gtype__)
                     or any(formats.contain_mime_type(m) for m in image_mimes))
        if not has_image:
            return False

        def on_texture(clip, result):
            try:
                texture = clip.read_texture_finish(result)
            except Exception:  # noqa: BLE001 - not actually an image; ignore
                return
            if texture is not None and chat_id == self._chat_id:
                self._stage_image(texture)

        clipboard.read_texture_async(None, on_texture)
        return True

    # -- attach a file (any type) -----------------------------------------
    def _on_attach(self, _btn) -> None:
        if self._chat_id is None:
            return
        dialog = Gtk.FileDialog(title=_("Attach file"))
        folder = local_initial_folder()
        if folder is not None:
            dialog.set_initial_folder(folder)
        chat_id = self._chat_id
        dialog.open_multiple(self._window, None,
                             lambda d, r: self._on_attach_chosen(d, r, chat_id))

    def _on_attach_chosen(self, dialog, result, chat_id=None) -> None:
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error:
            return  # cancelled
        if files is None:
            return
        self._stage_gfiles([files.get_item(i) for i in range(files.get_n_items())],
                           chat_id)

    # Pictures up to this size are read into memory, previewed and sent
    # inline (re-encoded); anything else — and every non-image — is staged by
    # path and streamed to OneDrive at send time.
    _INLINE_IMAGE_MAX = 20 * 1024 * 1024
    _READ_SMALL_MAX = 8 * 1024 * 1024

    def _stage_gfiles(self, gfiles, chat_id) -> None:
        """Stage picked / dropped / pasted files for ``chat_id``. Reads run
        off-thread: the picker can browse into a FUSE mount, where a
        synchronous read means downloading the file on the GTK loop."""
        for gfile in gfiles:
            if gfile is not None:
                self._stage_gfile(gfile, chat_id)

    def _stage_gfile(self, gfile, chat_id) -> None:
        def work():
            info = gfile.query_info("standard::content-type,standard::size,"
                                    "standard::type", 0, None)
            if info.get_file_type() == Gio.FileType.DIRECTORY:
                raise GLib.Error.new_literal(
                    GLib.quark_from_string("cloudy"),
                    _("folders can't be sent — zip it first"), 0)
            ctype = Gio.content_type_get_mime_type(
                info.get_content_type() or "") or "application/octet-stream"
            size = info.get_size()
            name = gfile.get_basename() or ""
            path = gfile.get_path()
            inline_image = (ctype.startswith("image/") and ctype != "image/gif"
                            and size <= self._INLINE_IMAGE_MAX)
            if path and not inline_image and size > self._READ_SMALL_MAX:
                return None, path, size, ctype, name  # streamed at send time
            ok, data, _etag = gfile.load_contents(None)
            if not ok:
                raise GLib.Error.new_literal(
                    GLib.quark_from_string("cloudy"), _("read failed"), 0)
            return bytes(data), None, len(data), ctype, name

        def done(res, err) -> bool:
            if err is not None or res is None:
                self._window.add_toast(
                    _("Couldn't attach file: %s") % friendly_error(err))
            elif chat_id == self._chat_id:
                # Staged attachments belong to the chat they were picked
                # in — never slip one into a conversation opened since.
                data, path, size, ctype, name = res
                if data is not None:
                    self._stage_bytes(data, ctype, name)
                else:
                    self._stage_path(path, size, ctype, name)
            return False

        run_async(work, done)

    def _stage_image(self, texture) -> None:
        self._stage_bytes(texture.save_to_png_bytes().get_data(), "image/png",
                          "pasted-image.png")

    # OneDrive's per-file ceiling — Teams shares anything up to it. Files are
    # streamed from disk in upload-session chunks, so size isn't a memory cost.
    _MAX_ATTACH_BYTES = 250 * 1024 ** 3
    # Teams caps a single chat message at 10 attachments; exceeding it makes
    # Graph reject the whole send with an opaque "payload is invalid" 400, so
    # enforce the limit here (and again at send time) with a clear message.
    _MAX_ATTACH_PER_MESSAGE = 10

    def _can_stage(self, size: int) -> bool:
        if len(self._pending) >= self._MAX_ATTACH_PER_MESSAGE:
            self._window.add_toast(
                _("You can attach at most %d files per message.")
                % self._MAX_ATTACH_PER_MESSAGE)
            return False
        if size > self._MAX_ATTACH_BYTES:
            self._window.add_toast(_("File is too large to send (max 250 GB)."))
            return False
        return True

    def _stage_bytes(self, data, ctype: str, name: str = "") -> None:
        """Stage an attachment (paste or file) in the composer; sent on Send.
        Images get a thumbnail preview and are sent inline; any other file gets
        a generic icon chip and is sent as a OneDrive reference attachment.
        GIFs keep a preview but go up as files — re-encoding them for inline
        hosted content would freeze the animation on its first frame.

        Full-resolution bytes are kept for sending; the preview is a small
        thumbnail (a Picture's natural size = its paintable's, so scale the
        paintable, not just set_size_request)."""
        if not self._can_stage(len(data)):
            return
        try:
            preview = thumbnail_texture(data, 64)
        except Exception:  # noqa: BLE001 - not a decodable image → generic file
            preview = None
        is_gif = data[:4] == b"GIF8" or ctype == "image/gif"
        if preview is not None:
            chip = self._image_chip(preview)
            kind = "file" if is_gif else "image"
        else:
            chip, kind = self._file_chip(name or _("file"), ctype), "file"
        if not name:
            name = ("pasted-image.gif" if is_gif else "pasted-image.png"
                    ) if preview is not None else _("file")
        entry = {"data": data, "path": None, "size": len(data),
                 "ctype": ctype or "application/octet-stream",
                 "name": name, "kind": kind, "widget": chip}
        self._add_pending(entry)

    def _stage_path(self, path: str, size: int, ctype: str, name: str) -> None:
        """Stage a (large) local file by path — never read into memory; the
        upload streams it in chunks."""
        if not self._can_stage(size):
            return
        chip = self._file_chip(name or _("file"), ctype)
        entry = {"data": None, "path": path, "size": size,
                 "ctype": ctype or "application/octet-stream",
                 "name": name or _("file"), "kind": "file", "widget": chip}
        self._add_pending(entry)

    def _add_pending(self, entry) -> None:
        self._attach_remove_button(entry["widget"], entry)
        self._pending.append(entry)
        self._preview.append(entry["widget"])
        self._preview.set_visible(True)

    # -- drag-and-drop files / images onto the conversation ---------------
    def _on_drop(self, _target, value, _x, _y) -> bool:
        if self._chat_id is None or not self._supports_rich():
            return False
        if isinstance(value, Gdk.FileList):
            self._stage_gfiles(value.get_files(), self._chat_id)
            return True
        if isinstance(value, Gdk.Texture):
            self._stage_image(value)
            return True
        return False

    def _image_chip(self, preview) -> Gtk.Overlay:
        thumb = Gtk.Overlay(valign=Gtk.Align.CENTER)
        pic = Gtk.Picture.new_for_paintable(preview)
        pic.set_can_shrink(True)
        pic.add_css_class("cloudy-bubble-image")
        thumb.set_child(pic)
        return thumb

    def _file_chip(self, name: str, ctype: str) -> Gtk.Overlay:
        overlay = Gtk.Overlay(valign=Gtk.Align.CENTER)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                      margin_top=8, margin_bottom=8, margin_start=10, margin_end=10)
        box.add_css_class("card")
        icon = Gtk.Image.new_from_gicon(Gio.content_type_get_icon(
            ctype or "application/octet-stream"))
        icon.set_pixel_size(28)
        box.append(icon)
        label = Gtk.Label(label=name, xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE,
                          max_width_chars=20)
        box.append(label)
        overlay.set_child(box)
        return overlay

    def _attach_remove_button(self, overlay, entry) -> None:
        remove = Gtk.Button(icon_name="window-close-symbolic",
                            tooltip_text=_("Remove Attachment"),
                            halign=Gtk.Align.END, valign=Gtk.Align.START)
        remove.add_css_class("circular")
        remove.add_css_class("osd")
        remove.connect("clicked", lambda *_a: self._remove_pending(entry))
        overlay.add_overlay(remove)

    def _remove_pending(self, entry) -> None:
        if entry in self._pending:
            self._pending.remove(entry)
        self._preview.remove(entry["widget"])
        self._preview.set_visible(bool(self._pending))

    def _clear_pending(self) -> None:
        for entry in self._pending:
            self._preview.remove(entry["widget"])
        self._pending = []
        self._preview.set_visible(False)

    # -- reply / edit context bar ----------------------------------------
    def _set_reply(self, msg) -> None:
        if self._editing is not None:
            self._entry.set_text("")  # don't send the edit text as a reply
        self._editing = None
        self._reply_to = msg
        if msg is None:
            self._reply_bar.set_visible(False)
            return
        who = _("You") if msg.get("is_mine") else (msg.get("from") or _("someone"))
        snippet = (msg.get("text") or _("(image)")).replace("\n", " ")[:80]
        self._reply_lbl.set_text(_("Replying to %(who)s: %(text)s")
                                 % {"who": who, "text": snippet})
        self._reply_bar.set_visible(True)
        self._entry.grab_focus()

    def _start_edit(self, msg) -> None:
        self._reply_to = None
        self._editing = msg
        self._reply_lbl.set_text(_("Editing message — press Enter to save"))
        self._reply_bar.set_visible(True)
        markup = (msg.get("markup") or "").strip()
        self._entry.set_text(self._markup_to_markdown(markup) if markup
                             else (msg.get("text") or ""))
        self._entry.set_position(-1)
        self._entry.grab_focus()

    def _on_cancel_ctx(self) -> None:
        if self._editing is not None:
            self._entry.set_text("")
        self._editing = None
        self._reply_to = None
        self._reply_bar.set_visible(False)

    # -- @mentions --------------------------------------------------------
    def _load_members(self, chat_id) -> None:
        key = f"{self._account.id}:chat-members:{chat_id}"
        cached = self._cache().get(key)
        if cached is not None:
            self._chat_members = cached[0]

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_chat_members(chat_id)

        run_async(work, lambda res, err: self._on_members(chat_id, key, res, err))

    def _on_members(self, chat_id, key, members, error) -> bool:
        if error or members is None:
            return False
        self._cache().set(key, members)
        if chat_id == self._chat_id:
            self._chat_members = members
            self._update_header(chat_id, self._chat_name)
            # Pull presence for everyone in this chat (group rosters include
            # people not covered by the 1:1 chat-list presence batch).
            ids = [m["id"] for m in members if m.get("id")]
            if ids and self._account.provider == "microsoft":
                def work():
                    from .clients import build_account_client

                    client = build_account_client(
                        self._window.get_application(), self._account)
                    return client.get_presences(ids)

                run_async(work, self._on_presence)
        return False

    def _on_entry_changed(self, entry) -> None:
        text, pos = entry.get_text(), entry.get_position()
        before = text[:pos]
        at = before.rfind("@")
        token = None
        if at >= 0 and (at == 0 or before[at - 1] in " \n"):
            frag = before[at + 1:]
            if " " not in frag:
                token = frag
        if token is None or not self._chat_members:
            self._hide_mentions()
            return
        matches = [m for m in self._chat_members
                   if token.lower() in m["name"].lower()][:6]
        if matches:
            self._show_mentions(matches, at)
        else:
            self._hide_mentions()

    def _show_mentions(self, matches, at_index) -> None:
        if self._mention_pop is None:
            self._mention_pop = Gtk.Popover(has_arrow=False, autohide=False)
            self._mention_pop.set_parent(self._entry)
            self._mention_pop.set_position(Gtk.PositionType.TOP)
            self._mention_list = Gtk.ListBox()
            self._mention_list.add_css_class("menu")
            self._mention_list.connect("row-activated", self._on_mention_selected)
            self._mention_pop.set_child(self._mention_list)
        clear_listbox(self._mention_list)
        self._mention_at = at_index
        for m in matches:
            row = Gtk.ListBoxRow()
            row._member = m
            row.set_child(Gtk.Label(label=m["name"], xalign=0, margin_top=4,
                                    margin_bottom=4, margin_start=8, margin_end=8))
            self._mention_list.append(row)
        self._mention_pop.popup()

    def _hide_mentions(self) -> None:
        if self._mention_pop is not None:
            self._mention_pop.popdown()

    def _on_mention_selected(self, _list, row) -> None:
        m = row._member
        text, pos = self._entry.get_text(), self._entry.get_position()
        new = text[:self._mention_at] + "@" + m["name"] + " " + text[pos:]
        if not any(x["id"] == m["id"] for x in self._mentions):
            self._mentions.append(m)
        self._hide_mentions()
        self._entry.set_text(new)
        self._entry.set_position(self._mention_at + len(m["name"]) + 2)
        self._entry.grab_focus()

    # -- server-side message search --------------------------------------
    def _on_search_results(self, query, results, error) -> bool:
        # Ignore stale responses (the user kept typing) or a cleared search.
        if not self._search_mode or query.lower() != self._query:
            return False
        clear_listbox(self._list)
        self._chats_more_row = None  # cleared with the rest; drop the reference
        self._rows_by_id = {}
        # Matching loaded chats first (find a conversation by participant name),
        # then the server's message hits (find content in any chat).
        matches = [c for c in self._all_chats
                   if self._query in (c.get("name", "") or "").lower()]
        for chat in matches:
            row = self._chat_row(chat)
            # Key every row for patch_listbox: search rows bypass it when
            # built, but the next keystroke's _render_filtered must be able
            # to remove them — unkeyed rows would linger above the new list.
            row._patch_key = chat["id"]
            self._list.append(row)
            self._rows_by_id[chat["id"]] = row

        def add_section(text):
            row = self._section_row(text)
            row._patch_key = f"section:{text}"
            self._list.append(row)

        if error:
            add_section(_("Message search failed"))
            return False
        hits = results or []
        if matches and hits:
            add_section(_("Messages"))
        for i, hit in enumerate(hits):
            row = self._search_row(hit)
            row._patch_key = f"hit:{hit.get('message_id') or i}"
            self._list.append(row)
        if not matches and not hits:
            self._set_list_message(_("Nothing matches “%s”.") % query)
        return False

    @staticmethod
    def _section_row(text: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        lbl = Gtk.Label(label=text, xalign=0, margin_top=8, margin_bottom=4,
                        margin_start=12, margin_end=12)
        lbl.add_css_class("dim-label")
        lbl.add_css_class("caption-heading")
        row.set_child(lbl)
        return row

    def _search_row(self, hit) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=True)
        row._chat_id = hit.get("chat_id")
        # The hit's message id powers the jump-to-message on activation.
        row._message_id = hit.get("message_id")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name = Gtk.Label(label=hit.get("from") or _("Message"), xalign=0,
                         hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        name.add_css_class("heading")
        top.append(name)
        if hit.get("sent"):
            when = Gtk.Label(label=relative_time(hit["sent"]), xalign=1)
            when.add_css_class("dim-label")
            when.add_css_class("caption")
            top.append(when)
        box.append(top)
        snippet = (hit.get("snippet") or "").replace("\n", " ").strip()[:120]
        if snippet:
            snip = Gtk.Label(label=snippet, xalign=0,
                             ellipsize=Pango.EllipsizeMode.END)
            snip.add_css_class("dim-label")
            snip.add_css_class("caption")
            box.append(snip)
        row.set_child(box)
        return row

    # -- composer ---------------------------------------------------------
    def _on_send(self, *_args) -> None:
        chat_id = self._chat_id
        if chat_id is None:
            return
        text = self._entry.get_text().strip()

        if self._editing is not None:  # edit mode → PATCH the existing message
            mid = self._editing.get("id")
            mentions = [m for m in self._mentions if ("@" + m["name"]) in text]
            self._on_cancel_ctx()
            self._mentions = []
            if not text or not mid:
                return
            # Formatting / @mentions survive an edit as HTML (a plain-text
            # PATCH flattened a formatted message); Google edits stay text.
            rich = (self._supports_rich()
                    and bool(mentions or self._has_markdown(text)))
            content_html = mention_array = None
            if rich:
                content, mention_array = self._compose_html(text, mentions)
                content_html = f"<div>{content}</div>"
            # Show the new text straight away, in place. The old path
            # invalidated the cached thread and reloaded only the newest page,
            # which dropped every paged-in older message and yanked the scroll.
            self._apply_local_edit(chat_id, mid, text, content_html)

            def work_edit():
                from .clients import build_account_client

                client = build_account_client(self._window.get_application(), self._account)
                if rich:
                    return client.edit_chat_message(
                        chat_id, mid, text, content_html=content_html,
                        mentions=mention_array)
                return client.edit_chat_message(chat_id, mid, text)

            run_async(work_edit, lambda _r, error: self._on_edited(chat_id, error))
            return

        images = [(e["data"], e["ctype"])
                  for e in self._pending if e.get("kind", "image") == "image"]
        # A file is its bytes, or its local path when staged by path (large
        # files stream from disk at upload time).
        files = [(e["data"] if e.get("data") is not None else e["path"],
                  e["ctype"], e.get("name", "file"))
                 for e in self._pending if e.get("kind") == "file"]
        # Prune mentions the user has edited back out — a stale one forced the
        # rich (HTML) send path, which Google Chat rejects outright.
        mentions = [m for m in self._mentions if ("@" + m["name"]) in text]
        if not text and not images and not files:
            return
        if len(images) + len(files) > self._MAX_ATTACH_PER_MESSAGE:
            # Keep the composer (and its attachments) intact so the user can
            # remove a few rather than losing everything.
            self._window.add_toast(
                _("You can attach at most %d files per message.")
                % self._MAX_ATTACH_PER_MESSAGE)
            return
        reply = None
        if self._reply_to is not None:
            if self._supports_rich() and self._reply_to.get("id"):
                # A real Teams reply (messageReference): recipients get the
                # quote card that jumps to the original, not pasted text.
                r = self._reply_to
                reply = {"id": r.get("id"), "from_id": r.get("from_id", ""),
                         "from": (_("You") if r.get("is_mine") and not r.get("from")
                                  else r.get("from") or ""),
                         "text": (r.get("text") or _("(attachment)")
                                  ).replace("\n", " ")[:200]}
            else:  # Google: no reply API — prepend a quote of the message
                quoted = (self._reply_to.get("text") or _("(image)")
                          ).replace("\n", " ")[:200]
                text = f"“{quoted}”\n{text}".strip()
        self._entry.set_text("")
        self._clear_pending()
        self._mentions = []
        self._set_reply(None)
        # Optimistic echo for every send (plain or rich): the message bubble —
        # with any attached images rendered straight from memory and files as
        # chips — appears and the thread scrolls to the bottom immediately,
        # instead of waiting for the server round-trip + reconcile poll.
        bubble = self._render_pending(chat_id, text, images, files, reply)
        self._send_message(chat_id, text, images, files, mentions, bubble, reply)

    # Inline (hostedContents) images travel base64 inside ONE JSON request,
    # and Graph refuses requests over ~4 MB. Re-encoded images past this
    # budget are sent as OneDrive files instead of failing the whole message.
    _INLINE_IMAGES_BUDGET = 2_800_000

    @classmethod
    def _split_inline_images(cls, encoded):
        """``(inline, overflow)``: inline images within the request budget,
        the rest to upload as files (``[(bytes, ctype, name)]``)."""
        inline, overflow, used = [], [], 0
        for i, (data, ctype) in enumerate(encoded, start=1):
            if used + len(data) <= cls._INLINE_IMAGES_BUDGET:
                used += len(data)
                inline.append((data, ctype))
            else:
                overflow.append((data, ctype, f"image-{i}.png"))
        return inline, overflow

    @staticmethod
    def _file_size(data) -> int:
        if isinstance(data, (bytes, bytearray)):
            return len(data)
        try:
            import os

            return os.path.getsize(data)
        except (OSError, TypeError):
            return 0

    def _send_message(self, chat_id, text, images, files, mentions, bubble=None,
                      reply=None) -> None:
        """Fire a chat send and reconcile its optimistic ``bubble``. Reused by
        the composer and by the Retry button on a failed bubble — on error the
        bubble is flagged un-sent (with Retry) instead of the thread reloading,
        so the typed message + attachments are never lost.

        ``images`` is ``[(bytes, ctype)]`` sent inline; ``files`` is
        ``[(bytes | path, ctype, name)]`` uploaded to OneDrive and sent as
        reference attachments (so any file type can be shared, not just
        images); ``reply`` quotes the message being answered."""
        if bubble is not None:
            self._mark_sending(bubble)
            self._optimistic = {"chat_id": chat_id, "widget": bubble,
                                "text": text, "confirmed_id": None}
        # Rich (HTML) send when there are images, files, @mentions, a reply or
        # markdown formatting; otherwise a cheap plain-text send.
        rich = bool(images or files or mentions or reply or self._has_markdown(text))
        if rich and self._account.provider == "google" and not images and not files:
            rich = False  # Google has no rich send — text-only sends go plain
        total = sum(self._file_size(d) for d, _c, _n in files or [])
        progress = self._progress_reporter(bubble, total) if files else None

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            if rich:
                # Re-encode outgoing images here, off the GTK thread: it's pure
                # Pillow (thread-safe), and several full-size screenshots took
                # long enough on the main loop to freeze the window on Send.
                encoded = [self._image_for_send(d) for d, _c in images]
                inline, overflow = self._split_inline_images(encoded)
                send_images = inline or None
                file_atts = []
                done = 0
                for data, ctype, name in list(files) + overflow:
                    kwargs = {"chat_id": chat_id}
                    if progress is not None:
                        kwargs["progress"] = (
                            lambda sent, _t, base=done: progress(base + sent))
                    file_atts.append(client.upload_chat_file(name, data, ctype,
                                                             **kwargs))
                    done += self._file_size(data)
                content, mention_array = self._compose_html(text, mentions)
                html_body = f"<div>{content}</div>"
                extra = {"reply_to": reply} if reply else {}
                try:
                    return client.send_chat_html(
                        chat_id, html_body, mention_array,
                        send_images, file_atts, **extra)
                except Exception:  # noqa: BLE001 - degrade instead of failing
                    if reply:
                        # The quote reference was refused: keep the message
                        # (and its already-uploaded files), quoting as text.
                        quote = html.escape(f"{reply.get('from') or ''}: "
                                            f"{reply.get('text') or ''}".strip(": "))
                        try:
                            return client.send_chat_html(
                                chat_id, f"<blockquote>{quote}</blockquote>"
                                + html_body, mention_array, send_images, file_atts)
                        except Exception:  # noqa: BLE001
                            pass
                    # A formatting/@mention-only message can still go out as
                    # plain text. One carrying images or files can't: the plain
                    # fallback would report success while silently dropping
                    # them, so let the bubble fail (with Retry) instead.
                    if send_images or file_atts or not text:
                        raise
                    return client.send_chat_message(chat_id, text)
            return client.send_chat_message(chat_id, text)

        run_async(work, lambda result, error: self._on_message_sent(
            chat_id, error, text, images, files, mentions, bubble, result, reply))

    def _progress_reporter(self, bubble, total: int):
        """A thread-safe ``progress(sent_bytes)`` that updates the echo's
        "Uploading NN%" caption on the main loop."""
        label = getattr(bubble, "_progress_lbl", None) if bubble is not None else None
        if label is None or total <= 0:
            return None

        def report(sent: int) -> None:
            pct = min(100, int(sent * 100 / total))

            def apply():
                label.set_text(_("Uploading %d%%") % pct)
                label.set_visible(True)
                return False

            GLib.idle_add(apply)

        return report

    _URL_RE = re.compile(r"(?i)\bhttps?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]]")
    _MD_CODEBLOCK = re.compile(r"```\n?(.+?)\n?```", re.DOTALL)
    _MD_CODE = re.compile(r"`([^`\n]+)`")
    _MD_STRIKE = re.compile(r"(?<!\S)~~(.+?)~~(?!\S)", re.DOTALL)

    @classmethod
    def _has_markdown(cls, text: str) -> bool:
        return bool(_MD_BOLD.search(text) or _MD_ITALIC.search(text)
                    or cls._MD_CODE.search(text) or cls._MD_CODEBLOCK.search(text)
                    or cls._MD_STRIKE.search(text))

    @classmethod
    def _compose_html(cls, text, mentions):
        """Escape ``text``, wrap each picked '@Name' in an <at> tag (building the
        Graph mentions array), and render markdown: **bold**, _italic_,
        ~~strike~~, `code`, ```code blocks``` and bare URLs as links. Code and
        URLs are shielded first so their underscores/asterisks stay literal."""
        content = html.escape(text)
        shield: list[str] = []

        def keep(fragment: str) -> str:
            shield.append(fragment)
            return f"\x00{len(shield) - 1}\x00"

        content = cls._MD_CODEBLOCK.sub(
            lambda m: keep(f"<pre><code>{m.group(1)}</code></pre>"), content)
        content = cls._MD_CODE.sub(lambda m: keep(f"<code>{m.group(1)}</code>"),
                                   content)
        content = cls._URL_RE.sub(
            lambda m: keep(f'<a href="{m.group(0)}">{m.group(0)}</a>'), content)
        out = []
        for m in mentions:
            token = "@" + html.escape(m["name"])
            if token in content:
                idx = len(out)
                content = content.replace(
                    token, f'<at id="{idx}">{html.escape(m["name"])}</at>', 1)
                out.append({
                    "id": idx, "mentionText": m["name"],
                    "mentioned": {"user": {
                        "id": m["id"], "displayName": m["name"],
                        "userIdentityType": "aadUser"}},
                })
        content = _MD_BOLD.sub(r"<b>\1</b>", content)
        content = _MD_ITALIC.sub(r"<i>\1</i>", content)
        content = cls._MD_STRIKE.sub(r"<s>\1</s>", content)
        content = content.replace("\n", "<br>")
        # Code blocks keep their own line breaks; everything else got <br>.
        return re.sub("\x00(\\d+)\x00", lambda m: shield[int(m.group(1))],
                      content), out

    @classmethod
    def _linkify_markup(cls, text: str) -> str:
        """Pango markup for a plain-text message with its URLs clickable, or
        ``""`` when it has none (the caller then renders plain text)."""
        if not cls._URL_RE.search(text or ""):
            return ""
        parts, pos = [], 0
        for m in cls._URL_RE.finditer(text):
            parts.append(GLib.markup_escape_text(text[pos:m.start()]))
            url = GLib.markup_escape_text(m.group(0))
            parts.append(f'<a href="{url}">{url}</a>')
            pos = m.end()
        parts.append(GLib.markup_escape_text(text[pos:]))
        return "".join(parts)

    @staticmethod
    def _markup_to_markdown(markup: str) -> str:
        """Turn a received message's Pango markup back into the composer's
        markdown so editing it doesn't silently drop its formatting."""
        s = re.sub(r"(?is)<b>(.*?)</b>", r"**\1**", markup)
        s = re.sub(r"(?is)<i>(.*?)</i>", r"_\1_", s)
        s = re.sub(r"(?is)<s>(.*?)</s>", r"~~\1~~", s)
        s = re.sub(r"(?is)<tt>(.*?)</tt>",
                   lambda m: (f"```{m.group(1)}```" if "\n" in m.group(1)
                              else f"`{m.group(1)}`"), s)
        s = re.sub(r"<[^>]+>", "", s)
        return html.unescape(s).strip()

    def _render_pending(self, chat_id, text, images=None, files=None, reply=None):
        """Append the optimistic echo of a just-sent message and return its
        widget (``None`` when nothing was rendered). Each send gets its OWN
        echo — reading ``self._optimistic`` back instead handed a files-only
        send the previous message's still-unconfirmed bubble."""
        if chat_id != self._chat_id or (not text and not images and not files):
            return None
        # Drop a "No messages yet" / "Loading…" hint, but nothing else — a
        # failed bubble with its Retry button must survive.
        self._remove_hints()
        # Stamp "now" so the optimistic bubble shows its time straight away — the
        # authoritative reload then replaces it with the same time, so nothing
        # visibly "pops in" later.
        now_iso = datetime.now().astimezone().isoformat()
        # Float this chat to the top of the list immediately (don't wait for the
        # reconcile poll). Use a UTC stamp so it sorts correctly against Graph's
        # Z-suffixed createdDateTime values.
        prev = ((text or "").strip() or (_("(image)") if images else "")
                or (files[0][2] if files else ""))
        # Z-suffixed like Graph's createdDateTime, so the string compare in
        # _bump_chat (and the list sort) sees a consistent format.
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._bump_chat(stamp, prev, True, chat_id=chat_id)
        # Echo any attached images straight from memory (no fetch round-trip).
        attachments = [{"content_type": ctype or "image/png", "data": data,
                        "name": "image"} for data, ctype in (images or [])]
        # Files show as (not-yet-openable) chips until the server copy lands.
        attachments += [{"content_type": ctype or "application/octet-stream",
                         "name": name or _("file"), "url": "", "kind": "file"}
                        for _data, ctype, name in (files or [])]
        bubble = self._bubble(
            {"text": text, "is_mine": True, "sent": now_iso, "from": "",
             "attachments": attachments,
             "markup": (self._echo_markup(text) if self._has_markdown(text)
                        else ""),
             "reply_to": ({"text": reply.get("text"), "from": reply.get("from")}
                          if reply else None)})
        if files:
            self._add_progress_label(bubble)
        self._thread.append(bubble)
        self._animate_in(bubble)
        # Show the clock straight away so the Sending→Sent affordance is visible
        # during the optimistic window (the reconcile poll flips it to a check).
        self._set_status(bubble, "sending")
        icon = getattr(bubble, "_status_icon", None)
        if icon is not None:
            icon.set_visible(True)
        # _send_message registers this echo as self._optimistic so the
        # authoritative reload adopts THIS widget in place (status flips
        # Sending→Sent) rather than rebuilding the thread.
        self._scroll_to_bottom()
        return bubble

    @classmethod
    def _echo_markup(cls, text: str) -> str:
        """Pango markup for the echo of a formatted send, so **bold** shows
        bold immediately instead of as raw asterisks until the server copy."""
        try:
            from ..modules.microsoft365.graph_markup import html_to_pango

            return html_to_pango(f"<div>{cls._compose_html(text, [])[0]}</div>")
        except Exception:  # noqa: BLE001 - fall back to the raw text
            return ""

    @staticmethod
    def _add_progress_label(bubble) -> None:
        icon = getattr(bubble, "_status_icon", None)
        foot = icon.get_parent() if icon is not None else None
        if foot is None:
            return
        lbl = Gtk.Label(label=_("Uploading…"))
        lbl.add_css_class("caption")
        lbl.add_css_class("dim-label")
        foot.append(lbl)
        bubble._progress_lbl = lbl  # type: ignore[attr-defined]

    def _apply_local_edit(self, chat_id, mid, text, content_html=None) -> None:
        """Optimistically rewrite an edited message in the cached thread and
        swap just its bubble — the reconcile poll then confirms (no-op) or
        restores the server's text."""
        cache = self._cache()
        cached = cache.get(self._msg_key(chat_id))
        if not cached:
            return
        target = next((m for m in cached[0] if m.get("id") == mid), None)
        if target is None:
            return
        target["text"] = text
        # A plain edit has no markup; a formatted one shows its formatting
        # straight away (the reconcile poll then confirms the server copy).
        target["markup"] = self._echo_markup(text) if content_html else ""
        target["edited"] = True
        cache.set(self._msg_key(chat_id), cached[0])
        if chat_id == self._chat_id:
            self._update_one_bubble(target)

    def _on_edited(self, chat_id, error) -> bool:
        if error:
            self._window.add_toast(_("Couldn't edit: %s") % friendly_error(error))
        # Reconcile through the scroll-preserving merge path either way: on
        # success it confirms the new text, on failure it restores the old one.
        if chat_id == self._chat_id:
            self._poll_fetch(chat_id)
        return False

    def _on_message_sent(self, chat_id, error, text=None, images=None,
                         files=None, mentions=None, bubble=None,
                         result=None, reply=None) -> bool:
        """After sending a NEW message: don't reload immediately — the server
        often hasn't indexed it yet, so a reload would drop the optimistic bubble
        and jump the view up. The optimistic echo already shows it; reconcile a
        moment later (server has indexed it by then) via the scroll-preserving
        poll path."""
        progress = getattr(bubble, "_progress_lbl", None)
        if progress is not None:
            progress.set_visible(False)
        if error:
            self._window.add_toast(_("Couldn't send: %s") % friendly_error(error))
            # Keep the bubble in place and offer Retry rather than reloading the
            # thread (which would discard the typed message + attached images).
            if bubble is not None:
                self._mark_failed(bubble, lambda: self._send_message(
                    chat_id, text, images, files, mentions, bubble, reply), chat_id)
            return False

        # The POST returns the created chatMessage — pin its id on the echo so
        # adoption matches by id. Text equality never matches a rich send (the
        # server copy is the HTML-ified body), which duplicated the bubble.
        opt = self._optimistic
        if (bubble is not None and isinstance(opt, dict)
                and opt.get("widget") is bubble and opt.get("chat_id") == chat_id
                and isinstance(result, dict)):
            mid = result.get("id")
            if mid:
                opt["confirmed_id"] = mid
                if mid in self._bubble_widgets and chat_id == self._chat_id:
                    # A poll already rendered the server copy while the POST was
                    # still in flight (slow image upload): the echo can't be
                    # adopted any more, and the reconcile poll would be a
                    # signature no-op — drop the duplicate echo now.
                    if bubble.get_parent() is self._thread:
                        self._thread.remove(bubble)
                    self._optimistic = None
                    self._apply_status(self._visible_messages(chat_id))

        def reconcile() -> bool:
            self._poll_fetch(chat_id)  # _on_poll updates the cache + re-renders
            return False

        GLib.timeout_add(1500, reconcile)
        return False

    def _mark_sending(self, outer) -> None:
        """Reset a bubble to the 'sending' state, clearing any prior failed
        badge + Retry button (used when a Retry re-fires the send)."""
        btn = getattr(outer, "_retry_btn", None)
        if btn is not None:
            foot = btn.get_parent()
            if foot is not None:
                foot.remove(btn)
            outer._retry_btn = None  # type: ignore[attr-defined]
        # No longer failed: stop shielding it from full re-renders (on success
        # the reconcile adopts it; on another failure _mark_failed re-adds it).
        self._failed_bubbles = [(c, w) for c, w in self._failed_bubbles
                                if w is not outer]
        icon = getattr(outer, "_status_icon", None)
        if icon is not None:
            icon.remove_css_class("error")
            icon.set_visible(True)
        self._set_status(outer, "sending")

    def _mark_failed(self, outer, resend_cb, chat_id) -> None:
        """Flag a bubble as un-sent: a red badge + a Retry button that re-fires
        the same send. The bubble stays put (we don't reload on failure).
        ``chat_id`` is the conversation the send targeted — recorded at failure
        time, not read from ``self._chat_id`` (which may have switched away
        while the send was in flight)."""
        # Drop the optimistic pointer so a later background poll's _apply_status
        # won't hide this bubble's failed badge; track it instead so a full
        # thread re-render re-appends it rather than destroying the un-sent
        # message (and its Retry button / in-memory attachments). Only when it
        # points at THIS bubble — a newer send's echo must stay adoptable.
        if (self._optimistic or {}).get("widget") is outer:
            self._optimistic = None
        if not any(w is outer for _c, w in self._failed_bubbles):
            self._failed_bubbles.append((chat_id, outer))
        icon = getattr(outer, "_status_icon", None)
        if icon is None:
            return
        icon.set_from_icon_name("dialog-error-symbolic")
        icon.set_tooltip_text(_("Not sent"))
        icon.add_css_class("error")
        icon.set_visible(True)
        foot = icon.get_parent()
        if foot is not None and getattr(outer, "_retry_btn", None) is None:
            btn = Gtk.Button(label=_("Retry"))
            btn.add_css_class("flat")
            btn.add_css_class("caption")
            btn.connect("clicked", lambda _b: resend_cb())
            foot.append(btn)
            outer._retry_btn = btn  # type: ignore[attr-defined]

    # -- per-message actions popover --------------------------------------
    def _show_actions(self, msg, anchor, x, y) -> None:
        """Pop up the actions menu (quick reactions + Reply/Forward/Copy/…) at
        the click point. As a popover it sits outside the bubble, so it never
        covers the message text."""
        pop = Gtk.Popover(has_arrow=True)
        pop.add_css_class("menu")
        pop.set_parent(anchor)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)
        pop.set_child(self._actions_box(msg, pop))
        # Unparent on close, but only if the anchor bubble still exists — a poll
        # re-render can destroy it first (which otherwise trips a GTK assertion).
        pop.connect("closed", lambda p: p.unparent() if p.get_parent() else None)
        pop.popup()

    def _actions_box(self, msg, pop) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)

        # Two quick reactions + a picker button that opens the full set
        # (Teams only — Google Chat reactions aren't wired, every click failed).
        if self._supports_rich():
            react = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2,
                            margin_bottom=2)
            for emoji in self._QUICK_REACTIONS:
                rb = Gtk.Button(label=emoji, has_frame=False)
                rb.add_css_class("flat")
                rb.connect("clicked",
                           lambda _b, e=emoji: (pop.popdown(), self._react(msg, e)))
                react.append(rb)
            more_e = Gtk.MenuButton(icon_name="face-smile-symbolic",
                                    tooltip_text=_("More emoji"))
            more_e.add_css_class("flat")
            more_e.set_popover(self._reaction_popover(msg, pop))
            react.append(more_e)
            box.append(react)
            box.append(Gtk.Separator(margin_top=2, margin_bottom=2))

        def item(icon, label, fn, *, destructive=False):
            btn = Gtk.Button(has_frame=False)
            btn.add_css_class("flat")
            if destructive:
                btn.add_css_class("error")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            row.append(Gtk.Image.new_from_icon_name(icon))
            row.append(Gtk.Label(label=label, xalign=0, hexpand=True))
            btn.set_child(row)
            btn.connect("clicked", lambda *_a: (pop.popdown(), fn()))
            box.append(btn)

        item("mail-reply-sender-symbolic", _("Reply"), lambda: self._set_reply(msg))
        item("mail-forward-symbolic", _("Forward"), lambda: self._forward(msg))
        item("edit-copy-symbolic", _("Copy Text"), lambda: self._copy_text(msg))
        item("selection-mode-symbolic", _("Select"),
             lambda: self._enter_select_mode(msg))
        if self._has_downloadable(msg):
            item("document-save-symbolic", _("Download"),
                 lambda: self._download_attachments(msg))
        if msg.get("web_url"):
            item("insert-link-symbolic", _("Copy link"), lambda: self._copy_link(msg))
        if self._supports_rich() and msg.get("id"):
            pin = self._pinned_entry(msg.get("id"))
            if pin is not None:
                item("view-pin-symbolic", _("Unpin"), lambda: self._unpin(pin))
            else:
                item("view-pin-symbolic", _("Pin"), lambda: self._pin_message(msg))
        if msg.get("is_mine"):
            box.append(Gtk.Separator(margin_top=2, margin_bottom=2))
            item("document-edit-symbolic", _("Edit"), lambda: self._start_edit(msg))
            item("user-trash-symbolic", _("Delete"),
                 lambda: self._delete_msg(msg, None), destructive=True)
        return box

    def _copy_link(self, msg) -> None:
        url = (msg.get("web_url") or "").strip()
        if url:
            self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(url))
            self._window.add_toast(_("Link copied"))

    def _react(self, msg, emoji) -> None:
        chat_id, mid = self._chat_id, msg.get("id")
        if not mid:
            return
        # Toggle: if the message already carries this emoji, the click removes
        # OUR reaction (unsetReaction) instead of stacking another one. The row
        # only aggregates {emoji: count}, so this is a heuristic — an unset for
        # a reaction we never added fails server-side and rolls back via
        # _on_react_done's reload, which is honest without per-user data.
        # Prefer the live cached copy (the bubble's dict may be stale).
        cur = next((m for m in self._cached_messages(chat_id)
                    if m.get("id") == mid), msg)
        hit = next((r for r in (cur.get("reactions") or [])
                    if r.get("emoji") == emoji), None)
        # Graph rows say whether one of the reactions is ours; rows without
        # that field fall back to "the emoji is already there".
        already = bool(hit) and (hit.get("mine") if "mine" in hit else True)
        # Optimistic: apply the change immediately (preserving scroll), then
        # send it. The adaptive poll reconciles the authoritative count; a full
        # reload here would scroll the thread back to the bottom.
        if already:
            self._remove_local_reaction(chat_id, mid, emoji)
            op = "unset_reaction"
        else:
            self._add_local_reaction(chat_id, mid, emoji)
            op = "set_reaction"

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return getattr(client, op)(chat_id, mid, emoji)

        run_async(work, lambda _r, error: self._on_react_done(
            chat_id, mid, emoji, op, error))

    def _add_local_reaction(self, chat_id, mid, emoji) -> None:
        cache = self._cache()
        cached = cache.get(self._msg_key(chat_id))
        if not cached:
            return
        messages = cached[0]
        target = None
        for m in messages:
            if m.get("id") == mid:
                reactions = m.setdefault("reactions", [])
                hit = next((r for r in reactions if r.get("emoji") == emoji), None)
                if hit:
                    hit["count"] = hit.get("count", 1) + 1
                    hit["mine"] = True
                else:
                    reactions.append({"emoji": emoji, "count": 1, "mine": True,
                                      "users": []})
                target = m
                break
        cache.set(self._msg_key(chat_id), messages)
        # Rebuild ONLY that bubble in place — re-rendering the whole thread would
        # reorder nothing but reload every image and disturb the scroll position.
        if chat_id == self._chat_id and target is not None:
            self._update_one_bubble(target)

    def _remove_local_reaction(self, chat_id, mid, emoji) -> None:
        """The optimistic partner of an unsetReaction: drop one count of
        ``emoji`` from the cached message (removing the pill at zero) and swap
        just that bubble in place — mirroring :meth:`_add_local_reaction`."""
        cache = self._cache()
        cached = cache.get(self._msg_key(chat_id))
        if not cached:
            return
        messages = cached[0]
        target = None
        for m in messages:
            if m.get("id") == mid:
                reactions = m.setdefault("reactions", [])
                hit = next((r for r in reactions if r.get("emoji") == emoji), None)
                if hit:
                    if hit.get("count", 1) > 1:
                        hit["count"] = hit.get("count", 1) - 1
                        hit["mine"] = False
                    else:
                        reactions.remove(hit)
                target = m
                break
        cache.set(self._msg_key(chat_id), messages)
        if chat_id == self._chat_id and target is not None:
            self._update_one_bubble(target)

    def _update_one_bubble(self, msg) -> None:
        """Swap a single message's bubble for a freshly-built one at the same
        position, leaving the rest of the thread (and the scroll) untouched."""
        mid = msg.get("id")
        old = self._bubble_widgets.get(mid)
        if old is None or old.get_parent() is not self._thread:
            return
        prev = old.get_prev_sibling()
        new = self._bubble(msg)
        # Carry the delivery indicator over: it's shown on ONE bubble only
        # (_apply_status), and a fresh bubble starts hidden — reacting to or
        # editing my latest message made its check mark vanish.
        old_icon = getattr(old, "_status_icon", None)
        new_icon = getattr(new, "_status_icon", None)
        if old_icon is not None and new_icon is not None and old_icon.get_visible():
            new_icon.set_from_icon_name(old_icon.get_icon_name())
            new_icon.set_tooltip_text(old_icon.get_tooltip_text())
            new_icon.set_visible(True)
        self._bubble_widgets[mid] = new
        self._thread.remove(old)
        self._thread.insert_child_after(new, prev)  # prev=None → prepend
        # Keep the render bookkeeping in step with this in-place swap, so the
        # next adaptive poll (which returns the same reaction/edit from the
        # server) sees an unchanged signature and skips the full rebuild — a
        # rebuild would reload every image and yank the scroll position. Mirrors
        # what _delete_msg does after removing a bubble in place.
        new_sig = self._msg_sig(msg)
        self._rendered_sigs = [new_sig if s and s[0] == mid else s
                               for s in self._rendered_sigs]
        self._thread_sig = tuple(self._rendered_sigs)

    def _on_react_done(self, chat_id, mid, emoji, op, error) -> bool:
        if error:
            self._window.add_toast(_("Couldn't react: %s") % friendly_error(error))
            # Roll back the optimistic change by applying its inverse in place.
            # (Invalidating the thread and reloading the newest page instead
            # dropped every paged-in older message and jumped the scroll.)
            if op == "set_reaction":
                self._remove_local_reaction(chat_id, mid, emoji)
            else:
                self._add_local_reaction(chat_id, mid, emoji)
        return False

    def _copy_text(self, msg) -> None:
        text = (msg.get("text") or "").strip()
        if text:
            self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(text))
            self._window.add_toast(_("Copied"))

    def _forward(self, msg) -> None:
        # Graph can't re-post another message's attachments, so a forward
        # carries the text plus links to its files (which open for anyone the
        # file is shared with).
        self._open_new_chat(body=self._forward_body([msg]))

    @staticmethod
    def _forward_body(msgs) -> str:
        parts = []
        for m in msgs:
            text = (m.get("text") or "").strip()
            links = [f"{a.get('name') or _('file')}: {a['open_url']}"
                     for a in (m.get("attachments") or [])
                     if (a.get("open_url") or "").startswith("http")]
            parts.append("\n".join(p for p in [text, *links] if p))
        return "\n".join(p for p in parts if p)

    def _delete_msg(self, msg, bubble=None) -> None:
        chat_id, mid = self._chat_id, msg.get("id")
        if not mid:
            return
        # Pull the bubble immediately so Delete feels instant. Relying on the
        # server round-trip + reload didn't work: Graph's soft-delete is
        # eventually consistent, so the reload right after often still returns
        # the just-deleted message and the thread looked unchanged.
        if bubble is None:
            bubble = self._bubble_widgets.get(mid)
        if bubble is not None and bubble.get_parent() is self._thread:
            self._thread.remove(bubble)
        self._bubble_widgets.pop(mid, None)
        # Graph's soft-delete is eventually consistent: for a few seconds the
        # poll still returns this message as live and would re-add its bubble.
        # Remember it as locally-deleted so every render filters it out until the
        # server stops returning it — otherwise the deletion "needs a refresh".
        self._deleted_ids.add(mid)
        # Keep the render bookkeeping in step so a poll/reload doesn't rebuild
        # the deleted bubble back in from a stale (pre-consistency) response.
        self._rendered_sigs = [s for s in self._rendered_sigs if s[0] != mid]
        self._thread_sig = tuple(self._rendered_sigs)

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.delete_chat_message(chat_id, mid)

        run_async(work, lambda _r, error: self._on_deleted(chat_id, mid, error))

    def _on_deleted(self, chat_id, mid, error) -> bool:
        if error:
            self._window.add_toast(_("Couldn't delete: %s") % friendly_error(error))
            self._deleted_ids.discard(mid)  # un-hide it; the delete didn't happen
            if chat_id == self._chat_id:
                self._load_messages(chat_id)  # restore the optimistically-pulled bubble
            return False
        # Drop it from the cached thread too, so reopening the chat doesn't show
        # it again before the next revalidate.
        cache = self._cache()
        cached = cache.get(self._msg_key(chat_id))
        if cached is not None:
            cache.set(self._msg_key(chat_id),
                      [m for m in cached[0] if m.get("id") != mid])
        return False
