# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Teams surface: the hierarchical Team → channel → channel-content view.

Left pane = the Teams the user belongs to, each expanding to its channels.
Right pane = the selected channel, with the same tab strip Teams shows:

  * Conversation — the channel's posts (root post + threaded replies), with a
    composer to start a post and an inline reply box under each post.
  * Notes        — the team's (group) OneNote notebook: sections → pages, read
    as HTML and created/edited with the shared rich-text editor.

Microsoft work/school accounts only. Channel reads need ``ChannelMessage.Read.All``
(tenant-admin consent); a missing scope surfaces the same "Re-sign in" prompt the
Mail/Chat views use. Google has no channel/notes equivalent, so the Teams tab is
never offered for Google accounts (see core.interfaces.capabilities_of)."""

from __future__ import annotations

import html
import re
import weakref
from gettext import gettext as _

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from ..core.auth.msal_graph import SCOPES_CHANNELS
from ..modules.microsoft365.graph_markup import html_to_pango, strip_html
from .editor_window import EditorWindow
from .format import esc, relative_time
from .imaging import shrink_image_bytes, texture_from_png_bytes
from .metrics import SPACE_M, SPACE_S
from .source_nav import (
    SCOPE_HINT,
    action_row,
    attachment_chip,
    clear_listbox,
    ellipsize_dropdown,
    friendly_error,
    is_muted,
    is_pinned,
    is_scope_error,
    loading_box,
    run_async,
    status_page,
    toggle_mute,
    toggle_pin,
)

# The shared SCOPE_HINT copy talks about shared mailboxes; this tab's consent
# problem is the teams/channels permission set, so use a Teams-specific hint.
_TEAMS_SCOPE_HINT = _(
    "Cloudy needs extra permissions for teams and channels — "
    "sign out and back in to grant them.")


class NoteEditorWindow(EditorWindow):
    """OneNote page editor — its own non-modal window (the repo-wide
    editor-surface convention), never an inline Notes-pane form.

    The inline form used to be swapped into ``_page_content``, so opening any
    other channel/section while editing destroyed it — and the draft with it.
    The window instead captures everything Save needs at open time (team,
    section, page id, original title), so a mid-edit navigation changes
    nothing: Save PATCHes the captured ids and the post-save reload is guarded
    by :meth:`TeamsView._on_note_saved`. ``page=None`` creates a new page in
    the captured section."""

    def __init__(self, view, page, content_html: str = ""):
        original_title = "" if page is None else (page.get("title") or "")
        super().__init__(view._window,
                         title=original_title or _("New Page"),
                         primary_label=_("Save"))
        self._view = weakref.ref(view)  # the window can outlive the view
        self._main_window = view._window
        self._account = view._account
        self._app = (view._window.get_application()
                     if hasattr(view._window, "get_application") else None)
        self._team_id = view._team_id
        self._section_id = view._section_id
        self._page = page
        self._original_title = original_title

        from .message_view import _to_text  # plain-text fold of the page HTML
        from .rich_editor import RichTextEditor

        self._title_entry = Gtk.Entry(
            hexpand=True, placeholder_text=_("Page title"), text=original_title)
        self._editor = RichTextEditor()
        if page is not None and content_html:
            # The editor seeds from plain text, so existing formatting is not
            # preserved on edit (a known v1 limitation noted to the user).
            try:
                self._editor.set_plain_text(_to_text(content_html).strip())
            except Exception:  # noqa: BLE001
                pass

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._title_entry.set_margin_top(8)
        self._title_entry.set_margin_bottom(8)
        self._title_entry.set_margin_start(12)
        self._title_entry.set_margin_end(12)
        box.append(self._title_entry)
        box.append(Gtk.Separator())
        self._editor.set_margin_top(8)
        self._editor.set_margin_bottom(8)
        self._editor.set_margin_start(12)
        self._editor.set_margin_end(12)
        self._editor.set_vexpand(True)
        box.append(self._editor)
        self.set_body(box)
        self.connect("map", lambda *_a: self._title_entry.grab_focus())

    # -- save --------------------------------------------------------------
    def on_primary(self) -> None:
        title = self._title_entry.get_text().strip() or _("Untitled page")
        try:
            body_html, _imgs = self._editor.get_html()
        except Exception:  # noqa: BLE001 - fall back to plain text on editor error
            body_html = esc(self._editor.get_plain_text())
        page_id = None if self._page is None else self._page.get("id")
        original_title = self._original_title
        team_id, section_id = self._team_id, self._section_id
        app, account = self._app, self._account

        def work():
            from .clients import build_account_client

            client = build_account_client(app, account)
            if page_id is None:
                client.create_note_page(team_id, section_id, title, body_html)
            else:
                client.update_note_page(team_id, page_id, body_html,
                                        title=title,
                                        original_title=original_title)
            return True

        self.primary_btn.set_sensitive(False)
        self.toast(_("Saving…"))
        run_async(work, lambda _r, err: self._on_saved(err))

    def _on_saved(self, error) -> bool:
        if error is not None:
            # Keep the window (and the draft) open for a retry.
            self.primary_btn.set_sensitive(True)
            self.toast(_("Couldn't save: %s") % friendly_error(error))
            return False
        self._main_window.add_toast(_("Saved — it may take a moment to appear"))
        self.close()
        # Refresh the section only when the view still shows it. The view can
        # be gone entirely (account removed while the editor was open), so go
        # through the weakref and the GTK rooting, never a strong capture.
        view = self._view()
        if view is not None and view.get_root() is not None:
            view._on_note_saved(self._team_id, self._section_id)
        return False


class TeamsView(Adw.Bin):
    __gtype_name__ = "CloudyTeamsView"

    def __init__(self, window, account):
        super().__init__()
        self._window = window
        self._account = account

        # -- selection / data state --------------------------------------
        self._team_id = ""
        self._team_name = ""
        self._channel_id = ""
        self._channel_name = ""
        self._team_rows: dict[str, Adw.ExpanderRow] = {}
        self._loaded_channels: set[str] = set()
        # Notes (team group notebook)
        self._notebook_id = ""
        self._section_id = ""
        self._page_id = ""
        self._notes_loaded_for = ""  # team id whose notebook is currently shown
        # Live conversation poll: refetch the open channel's posts on a timer
        # (only while the view is on screen) so new posts/replies appear without
        # a manual refresh. _conv_sig fingerprints the rendered posts so a poll
        # re-renders only on a real change (no scroll jump / lost reply text).
        self._conv_poll_id = None
        self._conv_sig = None
        # Inline reply entries by post id, so a poll re-render can carry an
        # in-progress draft over into the rebuilt composer.
        self._reply_entries: dict[str, Gtk.Entry] = {}
        # url -> (texture, original bytes) of already-fetched inline images, so
        # a poll re-render reuses decoded images instead of re-downloading
        # every picture in the channel (cleared when switching channels).
        self._image_cache: dict = {}
        # channel id -> older-page cursor (Graph @odata.nextLink) powering the
        # "Load older messages" button atop the conversation.
        self._conv_tokens: dict = {}
        # Channel id whose older-page fetch is in flight (None = none). Per
        # channel: a late reply for a channel the user left must not clear
        # the flag of the one now loading (→ duplicate fetch).
        self._conv_loading = None

        self.set_child(self._build_layout())
        self._load_teams()
        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    # ------------------------------------------------------------------ #
    # Layout
    # ------------------------------------------------------------------ #
    def _build_layout(self) -> Gtk.Widget:
        # -- sidebar: Teams, each expanding to its channels --------------
        self._teams_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._teams_list.add_css_class("boxed-list")
        self._teams_list.set_margin_top(SPACE_S)
        self._teams_list.set_margin_bottom(SPACE_S)
        self._teams_list.set_margin_start(SPACE_S)
        self._teams_list.set_margin_end(SPACE_S)
        # Never scroll sideways: long team/channel names ellipsize instead.
        teams_scroll = Gtk.ScrolledWindow(
            vexpand=True, hexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER,
            child=self._teams_list)

        refresh = Gtk.Button(icon_name="view-refresh-symbolic",
                             tooltip_text=_("Refresh"))
        refresh.add_css_class("flat")
        refresh.connect("clicked", lambda *_a: self._reload())
        # Default title (the page's, in the standard bold style) and no back
        # button — on a narrow window the account header already has one.
        side_header = Adw.HeaderBar(
            show_start_title_buttons=False, show_end_title_buttons=False,
            show_back_button=False)
        side_header.pack_end(refresh)
        side_tb = Adw.ToolbarView()
        side_tb.add_top_bar(side_header)
        side_tb.set_content(teams_scroll)
        sidebar_page = Adw.NavigationPage(title=_("Teams"), child=side_tb)

        # -- content: the selected channel, with Conversation / Notes ----
        self._inner_stack = Adw.ViewStack()
        self._inner_stack.add_titled(
            self._build_conversation_pane(), "conversation", _("Conversation")
        ).set_icon_name("user-available-symbolic")
        self._inner_stack.add_titled(
            self._build_notes_pane(), "notes", _("Notes")
        ).set_icon_name("accessories-text-editor-symbolic")
        self._inner_stack.connect("notify::visible-child-name",
                                  self._on_inner_tab_changed)

        switcher = Adw.ViewSwitcher(policy=Adw.ViewSwitcherPolicy.WIDE)
        switcher.set_stack(self._inner_stack)
        content_header = Adw.HeaderBar(
            show_start_title_buttons=False, show_end_title_buttons=False,
            title_widget=switcher)
        # Star the open channel → it surfaces on the Dashboard Activity feed.
        self._star_btn = Gtk.Button(
            icon_name="non-starred-symbolic", visible=False,
            tooltip_text=_("Star this channel for the Dashboard"))
        self._star_btn.add_css_class("flat")
        self._star_btn.connect("clicked", self._on_star_clicked)
        content_header.pack_end(self._star_btn)
        # Mute the open channel → no notification banner or badge for it.
        self._mute_btn = Gtk.Button(
            icon_name="preferences-system-notifications-symbolic", visible=False,
            tooltip_text=_("Mute notifications for this channel"))
        self._mute_btn.add_css_class("flat")
        self._mute_btn.connect("clicked", self._on_mute_clicked)
        content_header.pack_end(self._mute_btn)
        content_tb = Adw.ToolbarView()
        content_tb.add_top_bar(content_header)
        content_tb.set_content(self._inner_stack)
        content_page = Adw.NavigationPage(title=_("Channel"), child=content_tb)

        self._split = Adw.NavigationSplitView(
            min_sidebar_width=280, max_sidebar_width=420,
            sidebar_width_fraction=0.34)
        self._split.set_sidebar(sidebar_page)
        self._split.set_content(content_page)
        return self._split

    def _build_conversation_pane(self) -> Gtk.Widget:
        self._conv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                                margin_top=12, margin_bottom=12,
                                margin_start=12, margin_end=12)
        self._conv_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True,
                                               child=self._conv_box)

        self._post_entry = Gtk.Entry(
            hexpand=True, placeholder_text=_("Start a post in this channel…"))
        self._post_entry.connect("activate", lambda *_a: self._send_post())
        post_btn = Gtk.Button(icon_name="document-send-symbolic",
                             tooltip_text=_("Post"))
        post_btn.add_css_class("suggested-action")
        post_btn.connect("clicked", lambda *_a: self._send_post())
        self._composer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                                margin_top=6, margin_bottom=10,
                                margin_start=12, margin_end=12)
        self._composer.append(self._post_entry)
        self._composer.append(post_btn)
        self._composer.set_visible(False)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self._conv_scroll)
        box.append(self._composer)
        return box

    def _build_notes_pane(self) -> Gtk.Widget:
        # Section + Page pickers in one top bar, content full-width below — a
        # flat layout (no nested split) so nothing gets clipped by the outer
        # Teams sidebar.
        self._section_dd = Gtk.DropDown.new_from_strings([])
        self._section_dd.set_hexpand(True)
        ellipsize_dropdown(self._section_dd, _("Section"))
        self._section_dd.connect("notify::selected", self._on_section_selected)
        self._page_dd = Gtk.DropDown.new_from_strings([])
        self._page_dd.set_hexpand(True)
        ellipsize_dropdown(self._page_dd, _("Page"))
        self._page_dd.connect("notify::selected", self._on_page_selected)
        self._suppress_page_dd = False
        new_page_btn = Gtk.Button(icon_name="document-new-symbolic",
                                  tooltip_text=_("New page"))
        new_page_btn.add_css_class("flat")
        new_page_btn.connect("clicked", lambda *_a: self._new_page())
        # No "Section"/"Page" captions (tooltips + accessible labels instead):
        # with them the bar didn't fit a phone-width window.
        self._notes_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=SPACE_S,
                                 margin_top=SPACE_S, margin_bottom=SPACE_S,
                                 margin_start=SPACE_M, margin_end=SPACE_M)
        self._notes_bar.append(self._section_dd)
        self._notes_bar.append(self._page_dd)
        self._notes_bar.append(new_page_btn)

        self._page_content = Adw.Bin(hexpand=True, vexpand=True)
        self._page_content.set_child(
            status_page("accessories-text-editor-symbolic", _("Notes"),
                        _("Select a page to read it.")))

        self._notes_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._notes_box.append(self._notes_bar)
        self._notes_box.append(Gtk.Separator())
        self._notes_box.append(self._page_content)
        # Until a channel is picked, the Notes tab shows a hint.
        self._notes_placeholder = status_page(
            "system-users-symbolic", _("No channel selected"),
            _("Pick a team and channel to see its notes."))
        self._notes_bin = Adw.Bin(child=self._notes_placeholder)
        return self._notes_bin

    # ------------------------------------------------------------------ #
    # Shared helpers
    # ------------------------------------------------------------------ #
    @property
    def _cache(self):
        return self._window.get_application().cache

    def _client(self):
        from .clients import build_account_client

        return build_account_client(self._window.get_application(), self._account)

    def _reload(self) -> None:
        self._cache.invalidate(prefix=f"{self._account.id}:")  # ":" — never microsoft-10
        self._loaded_channels.clear()
        self._notes_loaded_for = ""
        self._load_teams()
        if self._channel_id:
            self._load_conversation()

    def _unavailable_text(self, error: str) -> str:
        return _("Teams isn't available on this account. %s") % error

    # ------------------------------------------------------------------ #
    # Teams list (sidebar)
    # ------------------------------------------------------------------ #
    def _load_teams(self) -> None:
        cached = self._cache.get(f"{self._account.id}:teams")
        if cached is not None:
            self._render_teams(cached[0])
            if cached[1]:
                return  # fresh — no revalidate
        else:
            clear_listbox(self._teams_list)
            self._teams_list.append(self._loading_row(_("Loading teams…")))

        def work():
            return self._client().list_joined_teams()

        run_async(work, self._on_teams)

    def _on_teams(self, result, error) -> bool:
        if error is not None:
            clear_listbox(self._teams_list)
            if is_scope_error(error):
                self._teams_list.append(action_row(
                    _TEAMS_SCOPE_HINT, _("Sign In Again"),
                    lambda: self._window.sign_in_account(self._account)))
            else:
                self._teams_list.append(self._message_row(
                    self._unavailable_text(error)))
            return False
        self._cache.set(f"{self._account.id}:teams", result)
        self._render_teams(result)
        return False

    def _render_teams(self, teams) -> None:
        clear_listbox(self._teams_list)
        self._team_rows.clear()
        if not teams:
            self._teams_list.append(self._message_row(_("You're not a member of any team.")))
            return
        for team in teams:
            row = Adw.ExpanderRow(title=esc(team["name"]))
            row.set_icon_name("system-users-symbolic")
            self._team_rows[team["id"]] = row
            # Lazy-load channels the first time the team is expanded.
            row.connect("notify::expanded",
                        lambda r, _p, t=team: self._on_team_expanded(t, r))
            self._teams_list.append(row)

    def _on_team_expanded(self, team, row) -> None:
        if not row.get_expanded() or team["id"] in self._loaded_channels:
            return
        self._loaded_channels.add(team["id"])
        spinner = Adw.ActionRow(title=_("Loading channels…"))
        row.add_row(spinner)

        cached = self._cache.get(f"{self._account.id}:channels:{team['id']}")
        if cached is not None:
            row.remove(spinner)
            self._render_channels(team, row, cached[0])
            if cached[1]:
                return

        def work():
            return self._client().list_team_channels(team["id"])

        def done(result, error):
            try:
                row.remove(spinner)
            except Exception:  # noqa: BLE001 - already removed by cache path
                pass
            if error is not None:
                if cached is not None:
                    return False  # cached channels already shown — keep them
                msg = (SCOPE_HINT if is_scope_error(error)
                       else self._unavailable_text(error))
                # Replace (not stack) the error row: every failed collapse +
                # re-expand used to add another one.
                old = getattr(row, "_cloudy_err_row", None)
                if old is not None:
                    row.remove(old)
                err_row = Adw.ActionRow(title=esc(msg))
                err_row.add_css_class("dim-label")
                row.add_row(err_row)
                row._cloudy_err_row = err_row
                self._loaded_channels.discard(team["id"])  # retry on re-expand
                return False
            old = getattr(row, "_cloudy_err_row", None)
            if old is not None:
                row.remove(old)
                row._cloudy_err_row = None
            self._cache.set(f"{self._account.id}:channels:{team['id']}", result)
            self._render_channels(team, row, result)
            return False

        run_async(work, done)

    def _render_channels(self, team, row, channels) -> None:
        # Clear any previously-added child rows (revalidate path); ExpanderRow
        # exposes no list, so we track the rows we added ourselves.
        for existing in list(getattr(row, "_cloudy_channel_rows", [])):
            try:
                row.remove(existing)
            except Exception:  # noqa: BLE001
                pass
        added = []
        if not channels:
            empty = Adw.ActionRow(title=_("No channels"))
            empty.add_css_class("dim-label")
            row.add_row(empty)
            added.append(empty)
        for chan in channels:
            crow = Adw.ActionRow(title=esc(chan["name"]), activatable=True)
            crow.add_prefix(Gtk.Image.new_from_icon_name(
                "user-available-symbolic"))
            if chan.get("description"):
                crow.set_subtitle(esc(chan["description"]))
            crow.connect("activated",
                         lambda _r, t=team, c=chan: self._open_channel(t, c))
            row.add_row(crow)
            added.append(crow)
        row._cloudy_channel_rows = added

    # ------------------------------------------------------------------ #
    # Open a channel
    # ------------------------------------------------------------------ #
    def _open_channel(self, team, channel) -> None:
        if channel["id"] != self._channel_id:
            self._image_cache = {}  # drop the previous channel's decoded images
        self._team_id = team["id"]
        self._team_name = team["name"]
        self._channel_id = channel["id"]
        self._channel_name = channel["name"]
        self._split.set_show_content(True)
        self._composer.set_visible(True)
        self._update_star()
        self._load_conversation()
        # Notes are team-scoped; reload the notebook when the team changes.
        if self._notes_loaded_for != team["id"]:
            self._notes_loaded_for = ""
            self._notebook_id = ""
            self._section_id = ""
            self._page_id = ""
        if self._inner_stack.get_visible_child_name() == "notes":
            self._ensure_notes_loaded()

    def _update_star(self) -> None:
        active = bool(self._channel_id)
        self._star_btn.set_visible(active)
        self._mute_btn.set_visible(active)
        if not active:
            return
        pinned = is_pinned(self._account, "channel", "teams", self._channel_id)
        self._star_btn.set_icon_name(
            "starred-symbolic" if pinned else "non-starred-symbolic")
        muted = is_muted(self._account, "channel", self._channel_id)
        self._mute_btn.set_icon_name(
            "notifications-disabled-symbolic" if muted
            else "preferences-system-notifications-symbolic")
        self._mute_btn.set_tooltip_text(
            _("Unmute this channel") if muted
            else _("Mute notifications for this channel"))

    def _on_mute_clicked(self, _btn) -> None:
        if not self._channel_id:
            return
        muted = toggle_mute(self._window, self._account, kind="channel",
                            sid=self._channel_id)
        self._update_star()
        self._window.add_toast(
            _("Channel muted") if muted else _("Channel unmuted"))

    def _on_star_clicked(self, _btn) -> None:
        if not self._channel_id:
            return
        pinned = toggle_pin(
            self._window, self._account, kind="channel", source="teams",
            sid=self._channel_id, name=self._channel_name,
            team_id=self._team_id, team_name=self._team_name)
        self._star_btn.set_icon_name(
            "starred-symbolic" if pinned else "non-starred-symbolic")
        self._window.add_toast(
            _("Channel starred") if pinned else _("Channel unstarred"))

    def _on_inner_tab_changed(self, *_a) -> None:
        if (self._inner_stack.get_visible_child_name() == "notes"
                and self._channel_id):
            self._ensure_notes_loaded()

    # ------------------------------------------------------------------ #
    # Live conversation poll (only while the view is on screen)
    # ------------------------------------------------------------------ #
    _CONV_POLL_SECONDS = 25

    def _on_map(self, *_a) -> None:
        if self._conv_poll_id is None:
            self._conv_poll_id = GLib.timeout_add_seconds(
                self._CONV_POLL_SECONDS, self._conv_poll)

    def _on_unmap(self, *_a) -> None:
        if self._conv_poll_id is not None:
            GLib.source_remove(self._conv_poll_id)
            self._conv_poll_id = None

    def _conv_poll(self) -> bool:
        # Only poll the channel the user is actually looking at.
        if self._channel_id and \
                self._inner_stack.get_visible_child_name() == "conversation":
            team_id, channel_id = self._team_id, self._channel_id

            def work():
                return self._client().list_channel_messages_page(
                    team_id, channel_id)

            run_async(work,
                      lambda res, err: self._on_conv_poll(channel_id, res, err))
        return True  # keep the timer alive (removed on unmap)

    def _on_conv_poll(self, channel_id, result, error) -> bool:
        if error or result is None or channel_id != self._channel_id:
            return False
        posts, _next = result
        merged = self._merge_posts(self._cached_posts(), posts)
        self._cache.set(self._conv_key(), merged)
        if self._posts_signature(merged) != self._conv_sig:
            self._render_posts(merged)  # only re-render on a real change
        return False

    @staticmethod
    def _msg_sig(m) -> tuple:
        """A cheap fingerprint of one post/reply — changes when its text,
        attachments or reactions change (mirrors chat's ``_msg_sig``), so an
        edit, a new reaction or an attachment is noticed by the poll."""
        return (m.get("id", ""), m.get("sent", ""), m.get("text", ""),
                bool(m.get("system")), bool(m.get("deleted")),
                len(m.get("attachments") or []),
                tuple(sorted((r.get("emoji"), r.get("count"))
                             for r in (m.get("reactions") or []))))

    @classmethod
    def _posts_signature(cls, posts) -> tuple:
        """A fingerprint of the posts — ids, timestamps, text, attachment
        counts and reactions of every root post and reply — changes exactly
        when something the reader would notice does."""
        sig: list = []
        for p in posts or []:
            sig.append(cls._msg_sig(p))
            for r in p.get("replies") or []:
                sig.append(cls._msg_sig(r))
        return tuple(sig)

    # ------------------------------------------------------------------ #
    # Conversation (channel posts)
    # ------------------------------------------------------------------ #
    def _conv_key(self) -> str:
        return f"{self._account.id}:channelmsgs:{self._channel_id}"

    def _conv_token_key(self) -> str:
        # Older-messages cursor, cached beside the posts so pagination survives
        # closing/reopening the channel (the channelmsgs prefix invalidation
        # clears both).
        return f"{self._conv_key()}:cursor"

    def _cached_posts(self) -> list:
        cached = self._cache.get(self._conv_key())
        return list(cached[0]) if cached else []

    @staticmethod
    def _merge_posts(cached: list, page: list) -> list:
        """Merge a freshly-fetched newest ``page`` into the ``cached`` posts
        (both oldest-first): the page is authoritative for the window it covers
        while older history the user paged in below it is kept — so a poll can
        never truncate just-loaded older posts (mirrors chat's merge)."""
        if not cached or not page:
            return list(page or cached)
        page_ids = {p.get("id") for p in page if p.get("id")}
        window_start = page[0].get("sent", "") or ""
        older = [p for p in cached
                 if p.get("id") not in page_ids
                 and (p.get("sent", "") or "") <= window_start]
        return older + list(page)

    def _load_conversation(self) -> None:
        # Resume pagination where this channel left off (cached beside the
        # posts), so the "Load older messages" button shows instantly — also
        # on the fresh-cache early-return path below.
        token = self._cache.get(self._conv_token_key())
        self._conv_tokens[self._channel_id] = token[0] if token else None
        cached = self._cache.get(self._conv_key())
        if cached is not None:
            self._render_posts(cached[0])
            if cached[1]:
                return
        else:
            self._clear_box(self._conv_box)
            self._conv_box.append(loading_box(_("Loading posts…")))

        team_id, channel_id = self._team_id, self._channel_id

        def work():
            return self._client().list_channel_messages_page(team_id, channel_id)

        run_async(work,
                  lambda res, err: self._on_conversation(channel_id, res, err))

    def _on_conversation(self, channel_id, result, error) -> bool:
        if channel_id != self._channel_id:
            return False  # the user moved on to another channel
        if error is not None and self._cached_posts():
            # A background revalidate failed while cached posts are on screen:
            # keep them (like Calendar's _has_data) and just report it.
            self._window.add_toast(
                _("Couldn't refresh posts: %s") % friendly_error(error))
            return False
        if error is not None:
            self._clear_box(self._conv_box)
            if is_scope_error(error):
                self._conv_box.append(action_row(
                    _TEAMS_SCOPE_HINT, _("Sign In Again"),
                    lambda: self._window.sign_in_account(self._account)))
            else:
                self._conv_box.append(status_page(
                    "dialog-warning-symbolic", _("Couldn't load posts"),
                    error))
            return False
        posts, next_token = result
        self._conv_tokens[channel_id] = next_token
        self._cache.set(self._conv_token_key(), next_token)
        merged = self._merge_posts(self._cached_posts(), posts)
        self._cache.set(self._conv_key(), merged)
        self._render_posts(merged)
        # Reading the channel clears its new-post badge and advances the
        # notifier's watermark (same content-row shape it watermarks: root
        # posts and replies, system/deleted rows skipped).
        notifier = getattr(self._window.get_application(), "notifier", None)
        if notifier is not None and hasattr(notifier, "mark_channel_read"):
            newest = ""
            for p in merged:
                if p.get("system") or p.get("deleted"):
                    continue
                rows = [p, *(p.get("replies") or [])]
                for r in rows:
                    if r.get("system") or r.get("deleted"):
                        continue
                    sent = r.get("sent", "") or ""
                    if sent > newest:
                        newest = sent
            notifier.mark_channel_read(self._account.id, channel_id)
            if newest:
                notifier.note_channel_seen(self._account.id, channel_id, newest)
        return False

    def _render_posts(self, posts) -> None:
        self._conv_sig = self._posts_signature(posts)
        # A poll re-render must not eat an in-progress reply or yank the view:
        # carry non-empty drafts over, only autoscroll if the user was already
        # at (or near) the bottom, and otherwise preserve the reading position
        # by holding the distance-from-bottom across the rebuild.
        drafts = {pid: entry.get_text()
                  for pid, entry in self._reply_entries.items()
                  if entry.get_text()}
        adj = self._conv_scroll.get_vadjustment()
        at_bottom = (adj.get_value() + adj.get_page_size()
                     >= adj.get_upper() - 48)
        anchor = None if at_bottom else adj.get_upper() - adj.get_value()
        self._reply_entries = {}
        self._clear_box(self._conv_box)
        title = Gtk.Label(label=esc(self._channel_name), xalign=0)
        title.add_css_class("title-2")
        title.set_use_markup(True)
        self._conv_box.append(title)
        if not posts:
            self._conv_box.append(status_page(
                "user-available-symbolic", _("No posts yet"),
                _("Be the first to post in %s.") % self._channel_name))
            if at_bottom:
                GLib.idle_add(self._scroll_conv_to_bottom)
            return
        self._sync_older_row()
        for post in posts:
            self._conv_box.append(self._post_card(post))
        for pid, text in drafts.items():
            entry = self._reply_entries.get(pid)
            if entry is not None:
                entry.set_text(text)
                entry.set_position(-1)
        if at_bottom:
            GLib.idle_add(self._scroll_conv_to_bottom)
        elif anchor is not None:
            # Restore once the new content has laid out (idle runs after the
            # resize pass): the same distance from the bottom lands on the
            # same content, so reading older history isn't disturbed.
            GLib.idle_add(self._restore_conv_scroll, anchor)

    def _restore_conv_scroll(self, anchor: float) -> bool:
        adj = self._conv_scroll.get_vadjustment()
        adj.set_value(max(0.0, adj.get_upper() - anchor))
        return False

    def _sync_older_row(self) -> None:
        """A small "Load older messages" button atop the conversation when the
        channel has an older page available (the box is rebuilt on every
        render, so appending is enough — no removal bookkeeping)."""
        if not self._conv_tokens.get(self._channel_id):
            return
        loading = self._conv_loading == self._channel_id
        btn = Gtk.Button(
            label=_("Loading…") if loading else _("Load older messages"),
            halign=Gtk.Align.CENTER, sensitive=not loading)
        btn.add_css_class("flat")
        btn.connect("clicked", lambda *_a: self._load_older_posts())
        self._conv_box.append(btn)

    def _load_older_posts(self) -> None:
        token = self._conv_tokens.get(self._channel_id)
        if (not token or not self._channel_id
                or self._conv_loading == self._channel_id):
            return
        self._conv_loading = self._channel_id
        team_id, channel_id = self._team_id, self._channel_id

        def work():
            return self._client().list_channel_messages_page(
                team_id, channel_id, page_token=token)

        run_async(work,
                  lambda res, err: self._on_older_posts(channel_id, res, err))

    def _on_older_posts(self, channel_id, result, error) -> bool:
        if self._conv_loading == channel_id:
            self._conv_loading = None
        if error is not None or channel_id != self._channel_id:
            if error is not None:
                self._window.add_toast(
                    _("Couldn't load more: %s") % friendly_error(error))
                if channel_id == self._channel_id:
                    # Re-render to flip the button out of its "Loading…" state.
                    self._render_posts(self._cached_posts())
            return False
        older, next_token = result
        self._conv_tokens[channel_id] = next_token
        self._cache.set(self._conv_token_key(), next_token)
        # Prepend the older page (dropping anything already held — pages can
        # overlap) and rebuild; the anchor logic in _render_posts keeps the
        # view on the same content while history grows above it.
        base = self._cached_posts()
        base_ids = {p.get("id") for p in base if p.get("id")}
        older = [p for p in older if p.get("id") not in base_ids]
        full = older + base
        self._cache.set(self._conv_key(), full)
        self._render_posts(full)
        return False

    def _post_card(self, post) -> Gtk.Widget:
        # System events (members/calls/renames) and deleted-message tombstones
        # render as centered dim caption rows — no card, header or actions.
        if post.get("system"):
            return self._system_row(post)
        if post.get("deleted"):
            return self._deleted_row(post)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.add_css_class("card")
        card.set_margin_start(2)
        card.set_margin_end(2)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       margin_top=10, margin_bottom=10,
                       margin_start=12, margin_end=12)
        if post.get("subject"):
            subj = Gtk.Label(label=post["subject"], xalign=0, wrap=True)
            subj.add_css_class("heading")
            inner.append(subj)
        inner.append(self._message_block(post, heading=True))
        # Replies, indented under the root post.
        replies = post.get("replies") or []
        if replies:
            rbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                          margin_start=16, margin_top=4)
            rbox.add_css_class("cloudy-replies")
            for reply in replies:
                if reply.get("system"):
                    rbox.append(self._system_row(reply))
                elif reply.get("deleted"):
                    rbox.append(self._deleted_row(reply))
                else:
                    rbox.append(self._message_block(reply, heading=True))
            inner.append(rbox)
        # Inline reply composer.
        reply_entry = Gtk.Entry(hexpand=True, placeholder_text=_("Reply…"))
        send = Gtk.Button(icon_name="mail-reply-sender-symbolic",
                         tooltip_text=_("Reply"))
        send.add_css_class("flat")
        pid = post.get("id", "")
        if pid:
            self._reply_entries[pid] = reply_entry
        reply_entry.connect(
            "activate", lambda e, mid=pid: self._send_reply(mid, e))
        send.connect(
            "clicked", lambda _b, e=reply_entry, mid=pid: self._send_reply(mid, e))
        rcomp = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                       margin_top=4)
        rcomp.append(reply_entry)
        rcomp.append(send)
        inner.append(rcomp)
        card.append(inner)
        return card

    def _message_block(self, msg, *, heading: bool) -> Gtk.Widget:
        """One post/reply: sender + time header, then body, attachments,
        reactions. Shared by root posts and replies."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sender = (msg.get("from", "") or _("Unknown")).strip()
        name = Gtk.Label(label=sender, xalign=0)
        name.add_css_class("caption-heading")
        head.append(name)
        if msg.get("sent"):
            when = Gtk.Label(label=relative_time(msg["sent"]), xalign=0)
            when.add_css_class("dim-label")
            when.add_css_class("caption")
            head.append(when)
        box.append(head)

        # A replied-to message renders as a small quote (accent bar + author +
        # snippet) instead of a bogus "attachment" chip.
        reply = msg.get("reply_to")
        if reply and (reply.get("text") or reply.get("from")):
            box.append(self._reply_quote(reply))
        # A forwarded post shows its source the same way — without this the
        # card renders empty (the body is just an <attachment> placeholder).
        forward = msg.get("forward")
        if forward and (forward.get("text") or forward.get("from")):
            box.append(self._forward_quote(forward))

        text = (msg.get("text", "") or "").strip()
        markup = (msg.get("markup", "") or "").strip()
        if text or markup:
            body = Gtk.Label(label=text, xalign=0, wrap=True, selectable=True)
            body.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            # set_markup never raises on bad markup — it g_warns and leaves the
            # label empty — so pre-validate and fall back to the plain text.
            if markup and self._valid_markup(markup):
                body.set_markup(markup)
                body.connect("activate-link", self._on_link_activated)
            box.append(body)

        for att in msg.get("attachments", []) or []:
            # Images render as inline thumbnails (like Chat); other files as a
            # chip. Mirrors chat_view._bubble so the two surfaces look the same.
            # Channel hosted content needs the ChannelMessage scopes, not the
            # Chat ones fetch_bytes defaults to.
            if (att.get("content_type") or "").lower().startswith("image") \
                    and att.get("url"):
                box.append(self._lazy_image(
                    lambda u=att["url"]: self._client().fetch_bytes(
                        u, SCOPES_CHANNELS),
                    att.get("name") or "image", max_px=320,
                    url=att["url"]))
            else:
                box.append(attachment_chip(att, self._window))

        reactions = msg.get("reactions") or []
        if reactions:
            rbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4,
                          margin_top=2)
            for r in reactions:
                label = (f"{r['emoji']} {r['count']}"
                         if r.get("count", 0) > 1 else r["emoji"])
                chip = Gtk.Label(label=label)
                chip.add_css_class("cloudy-reaction")
                rbox.append(chip)
            box.append(rbox)
        return box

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

    @staticmethod
    def _reply_quote(reply) -> Gtk.Widget:
        """A compact quote of the message a post/reply is answering: an accent
        bar, the quoted author and a one-line snippet."""
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.add_css_class("cloudy-reply-quote")
        bar = Gtk.Box()
        bar.add_css_class("cloudy-reply-bar")
        box.append(bar)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        who = (reply.get("from") or "").strip() or _("Message")
        wlbl = Gtk.Label(label=who, xalign=0,
                         ellipsize=Pango.EllipsizeMode.END)
        wlbl.add_css_class("caption-heading")
        inner.append(wlbl)
        snippet = (reply.get("text") or _("(image)")).replace("\n", " ").strip()
        slbl = Gtk.Label(label=snippet[:120], xalign=0,
                         ellipsize=Pango.EllipsizeMode.END)
        slbl.add_css_class("caption")
        slbl.add_css_class("dim-label")
        inner.append(slbl)
        box.append(inner)
        return box

    @staticmethod
    def _forward_quote(forward) -> Gtk.Widget:
        """A quote of a forwarded post: a "Forwarded from X" header with a
        snippet of the original text. Static (no cross-chat jump): the original
        lives in another chat/channel this view can't open. Reuses the reply
        quote's accent-bar styling."""
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.add_css_class("cloudy-reply-quote")
        bar = Gtk.Box()
        bar.add_css_class("cloudy-reply-bar")
        box.append(bar)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        who = (forward.get("from") or "").strip()
        header = _("Forwarded from %s") % who if who else _("Forwarded message")
        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        icon = Gtk.Image.new_from_icon_name("mail-forward-symbolic")
        icon.set_pixel_size(12)
        icon.add_css_class("dim-label")
        hbox.append(icon)
        hlbl = Gtk.Label(label=header, xalign=0,
                         ellipsize=Pango.EllipsizeMode.END)
        hlbl.add_css_class("caption-heading")
        hbox.append(hlbl)
        inner.append(hbox)
        snippet = (forward.get("text") or _("(no preview)")
                   ).replace("\n", " ").strip()
        slbl = Gtk.Label(label=snippet[:200], xalign=0, wrap=True,
                         wrap_mode=Pango.WrapMode.WORD_CHAR,
                         ellipsize=Pango.EllipsizeMode.END, lines=3)
        slbl.add_css_class("caption")
        slbl.add_css_class("dim-label")
        inner.append(slbl)
        box.append(inner)
        return box

    @staticmethod
    def _system_row(post) -> Gtk.Widget:
        """A centered "X added Y" / "Call started" status line (no card, no
        reply box — it's not a message anyone can reply to)."""
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                        halign=Gtk.Align.CENTER, margin_top=4, margin_bottom=4)
        icon = Gtk.Image.new_from_icon_name("system-users-symbolic")
        icon.set_pixel_size(12)
        icon.add_css_class("dim-label")
        outer.append(icon)
        lbl = Gtk.Label(label=post.get("text", ""), wrap=True,
                        justify=Gtk.Justification.CENTER, max_width_chars=70)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lbl.add_css_class("dim-label")
        lbl.add_css_class("caption")
        outer.append(lbl)
        return outer

    @staticmethod
    def _deleted_row(post) -> Gtk.Widget:
        """The tombstone for a soft-deleted channel post/reply: keeps its
        position in the history (so the thread doesn't reshuffle) but offers
        no actions."""
        mine = bool(post.get("is_mine"))
        who = _("You") if mine else (
            (post.get("from") or "").strip() or _("Someone"))
        lbl = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                        max_width_chars=70)
        lbl.set_markup("<i>%s</i>" % esc(_("%s deleted this message") % who))
        lbl.add_css_class("dim-label")
        lbl.add_css_class("caption")
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                        halign=Gtk.Align.CENTER,
                        margin_top=4, margin_bottom=4)
        outer.append(lbl)
        return outer


    def _lazy_image(self, fetch, name: str = "image", *, max_px: int = 320,
                    url: str = "") -> Gtk.Widget:
        """A thumbnail that lazily downloads an (auth-gated) image via ``fetch``
        (a no-arg callable returning bytes) and, on click, opens it full size.
        Shared by channel image attachments and OneNote page images.

        Decoded thumbnails are cached per-view by URL (when given), so a poll
        re-render reuses the already-decoded image instantly instead of
        re-downloading every picture in the channel."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        cached = self._image_cache.get(url) if url else None
        if cached is not None:
            box.append(self._picture_for(cached[0], cached[1], name))
            return box
        placeholder = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        placeholder.append(Gtk.Image.new_from_icon_name("image-x-generic-symbolic"))
        placeholder.append(Gtk.Label(label=_("Loading image…")))
        box.append(placeholder)

        def done(result, error):
            if error or not result:
                placeholder.get_last_child().set_text(_("Image unavailable"))
                if error:
                    placeholder.set_tooltip_text(str(error))
                return False
            data, png = result
            try:
                texture = texture_from_png_bytes(png)
            except Exception as exc:  # noqa: BLE001 - undecodable payload
                placeholder.get_last_child().set_text(_("Image"))
                placeholder.set_tooltip_text(str(exc))
                return False
            if url:
                self._image_cache[url] = (texture, data)
            box.remove(placeholder)
            box.append(self._picture_for(texture, data, name))
            return False

        def work():
            data = fetch()
            png = shrink_image_bytes(data, max_px)
            return data, png

        run_async(work, done)
        return box

    def _picture_for(self, texture, data: bytes, name: str) -> Gtk.Picture:
        """Build a click-to-open Picture pinned to a decoded thumbnail."""
        pic = Gtk.Picture.new_for_paintable(texture)
        pic.set_can_shrink(False)
        pic.set_halign(Gtk.Align.START)
        pic.add_css_class("cloudy-bubble-image")
        pic.set_size_request(texture.get_width(), texture.get_height())
        pic.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
        tap = Gtk.GestureClick()
        tap.connect("released", lambda *_a: self._open_image_viewer(data, name))
        pic.add_controller(tap)
        return pic

    def _open_image_viewer(self, data: bytes, name: str = "image") -> None:
        from .media_window import ImageWindow

        ImageWindow(self._window, data, name).present()


    def _send_post(self) -> None:
        text = self._post_entry.get_text().strip()
        if not text or not self._channel_id:
            return
        self._post_entry.set_text("")
        team_id, channel_id = self._team_id, self._channel_id

        def work():
            return self._client().send_channel_message(team_id, channel_id, text)

        run_async(work,
                  lambda _r, err: self._after_send(
                      channel_id, err, self._post_entry, text))

    def _send_reply(self, message_id, entry) -> None:
        text = entry.get_text().strip()
        if not text or not message_id or not self._channel_id:
            return
        entry.set_text("")
        team_id, channel_id = self._team_id, self._channel_id

        def work():
            return self._client().reply_channel_message(
                team_id, channel_id, message_id, text)

        # A poll re-render rebuilds the reply entries (drafts carried over), so
        # resolve the entry for this post when the error arrives, not now.
        run_async(work, lambda _r, err: self._after_send(
            channel_id, err, self._reply_entries.get(message_id) or entry,
            text))

    def _after_send(self, channel_id, error, entry=None, text: str = "") -> bool:
        if error is not None:
            # A failed send must not destroy the typed text: put it back. Only
            # when still on the sending channel — the composer belongs to it.
            if (entry is not None and text
                    and channel_id == self._channel_id
                    and not entry.get_text()):
                entry.set_text(text)
                entry.set_position(-1)
            self._window.add_toast(_("Couldn't send: %s") % friendly_error(error))
            return False
        # Invalidate the channel the message was SENT to — _conv_key() is the
        # currently-open one, which is wrong if the user switched mid-send.
        self._cache.invalidate(
            prefix=f"{self._account.id}:channelmsgs:{channel_id}")
        if channel_id == self._channel_id:
            self._load_conversation()
        return False

    def _on_link_activated(self, _label, uri) -> bool:
        self._window.open_uri(uri)
        return True

    def _scroll_conv_to_bottom(self) -> bool:
        adj = self._conv_scroll.get_vadjustment()
        adj.set_value(adj.get_upper() - adj.get_page_size())
        return False

    # ------------------------------------------------------------------ #
    # Notes (team OneNote notebook)
    # ------------------------------------------------------------------ #
    def _ensure_notes_loaded(self) -> None:
        if not self._channel_id:
            self._notes_bin.set_child(self._notes_placeholder)
            return
        self._notes_bin.set_child(self._notes_box)
        if self._notes_loaded_for == self._team_id:
            return
        self._notes_loaded_for = self._team_id
        self._load_notebook()

    def _load_notebook(self) -> None:
        team_id = self._team_id
        self._page_content.set_child(loading_box(_("Loading notebook…")))

        def work():
            client = self._client()
            notebooks = client.list_notebooks(team_id)
            if not notebooks:
                return {"sections": []}
            notebook_id = notebooks[0]["id"]
            sections = client.list_note_sections(team_id, notebook_id)
            return {"notebook_id": notebook_id, "sections": sections}

        run_async(work, lambda res, err: self._on_notebook(team_id, res, err))

    def _on_notebook(self, team_id, result, error) -> bool:
        if team_id != self._team_id:
            return False
        if error is not None:
            msg = SCOPE_HINT if is_scope_error(error) else error
            self._page_content.set_child(status_page(
                "dialog-warning-symbolic", _("Couldn't load notes"), msg))
            self._set_sections([])
            return False
        self._notebook_id = result.get("notebook_id", "")
        sections = result.get("sections", [])
        self._sections = sections
        if not sections:
            self._section_id = ""
            self._set_sections(sections)
            self._page_content.set_child(status_page(
                "accessories-text-editor-symbolic", _("No notes yet"),
                _("This team's notebook has no sections.")))
            return False
        # Set the active section *before* populating the dropdown so its
        # notify::selected handler short-circuits (no duplicate page fetch).
        self._section_id = sections[0]["id"]
        self._set_sections(sections)
        self._load_pages()
        return False

    def _set_sections(self, sections) -> None:
        model = Gtk.StringList()
        for s in sections:
            model.append(s["name"])
        self._section_dd.set_model(model)
        self._section_dd.set_sensitive(bool(sections))

    def _on_section_selected(self, *_a) -> None:
        idx = self._section_dd.get_selected()
        sections = getattr(self, "_sections", [])
        if idx < 0 or idx >= len(sections):
            return
        section_id = sections[idx]["id"]
        if section_id == self._section_id:
            return
        self._section_id = section_id
        self._load_pages()

    def _load_pages(self) -> None:
        team_id, section_id = self._team_id, self._section_id
        self._set_pages([])
        self._page_content.set_child(loading_box(_("Loading pages…")))

        def work():
            return self._client().list_note_pages(team_id, section_id)

        run_async(work, lambda res, err: self._on_pages(section_id, res, err))

    def _on_pages(self, section_id, result, error) -> bool:
        if section_id != self._section_id:
            return False
        if error is not None:
            self._set_pages([])
            self._page_content.set_child(status_page(
                "dialog-warning-symbolic", _("Couldn't load pages"), error))
            return False
        self._set_pages(result or [])
        if not result:
            self._page_content.set_child(status_page(
                "accessories-text-editor-symbolic", _("No pages"),
                _("This section has no pages yet.")))
            return False
        # Open the first (most recent) page straight away.
        self._open_page(result[0])
        return False

    def _set_pages(self, pages) -> None:
        self._pages = pages
        self._suppress_page_dd = True
        model = Gtk.StringList()
        for p in pages:
            model.append(p["title"])
        self._page_dd.set_model(model)
        self._page_dd.set_sensitive(bool(pages))
        if pages:
            self._page_dd.set_selected(0)
        self._suppress_page_dd = False

    def _on_page_selected(self, *_a) -> None:
        if self._suppress_page_dd:
            return
        idx = self._page_dd.get_selected()
        pages = getattr(self, "_pages", [])
        if 0 <= idx < len(pages) and pages[idx]["id"] != self._page_id:
            self._open_page(pages[idx])

    def _open_page(self, page) -> None:
        self._page_id = page["id"]
        team_id, page_id = self._team_id, page["id"]
        self._page_content.set_child(loading_box(_("Loading page…")))

        def work():
            return self._client().get_note_page(team_id, page_id)

        run_async(work,
                  lambda res, err: self._on_page_content(page, res, err))

    def _on_page_content(self, page, result, error) -> bool:
        if page["id"] != self._page_id:
            return False
        if error is not None:
            self._page_content.set_child(status_page(
                "dialog-warning-symbolic", _("Couldn't load page"), error))
            return False
        self._show_page_reader(page, result or "")
        return False

    def _show_page_reader(self, page, content_html: str) -> None:
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                         margin_top=8, margin_bottom=8,
                         margin_start=16, margin_end=16)
        title = Gtk.Label(label=page["title"], xalign=0, hexpand=True,
                         wrap=True)
        title.add_css_class("title-3")
        toolbar.append(title)
        if page.get("web_url"):
            open_btn = Gtk.Button(icon_name="adw-external-link-symbolic",
                                 tooltip_text=_("Open in OneNote"))
            open_btn.add_css_class("flat")
            open_btn.connect("clicked",
                            lambda *_a: self._window.open_uri(page["web_url"]))
            toolbar.append(open_btn)
        edit_btn = Gtk.Button(label=_("Edit"))
        edit_btn.add_css_class("flat")
        edit_btn.connect("clicked",
                        lambda *_a: self._edit_page(page, content_html))
        toolbar.append(edit_btn)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(toolbar)
        box.append(Gtk.Separator())
        box.append(self._render_note_body(content_html))
        self._page_content.set_child(box)

    # The longest side of an offscreen widget GTK can upload as a single GL
    # texture is ~16k px on the Mesa/Intel path; a OneNote paragraph long enough
    # to render past that aborts in gsk_gpu_upload_cairo_op (the same crash we
    # dodged by dropping WebKit). One wrapped label of this many characters stays
    # comfortably under that ceiling, so any longer block is split across labels.
    _MAX_LABEL_CHARS = 12000

    def _render_note_body(self, content_html: str) -> Gtk.Widget:
        """Render a OneNote page natively: text blocks as wrapping labels and
        images as inline thumbnails, in a scrolled reading column.

        We deliberately avoid a WebView here — OneNote pages can be long, and a
        full-page WebKit snapshot overruns the GPU texture limit and crashes the
        renderer. Native widgets are clipped/culled, but a *single* very long
        paragraph can still grow one label past the GL texture limit and crash
        the same way, so over-long blocks are split across several labels."""
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body = content_html or ""
        m = re.search(r"(?is)<body[^>]*>(.*)</body>", body)
        inner = m.group(1) if m else body
        # Walk the body in document order, splitting out <img> tags so text and
        # pictures interleave the way they appear on the page.
        segments = re.split(r"(?is)(<img\b[^>]*?>)", inner)
        rendered_any = False
        for seg in segments:
            if not seg:
                continue
            if re.match(r"(?is)^<img\b", seg):
                src_m = re.search(r"""(?is)\bsrc=["']([^"']+)["']""", seg)
                if not src_m:
                    continue
                url = html.unescape(src_m.group(1))
                column.append(self._lazy_image(
                    lambda u=url: self._client().fetch_note_image(u),
                    _("image"), max_px=760, url=url))
                rendered_any = True
                continue
            markup = html_to_pango(seg)
            text = strip_html(seg)
            if not text:
                continue
            # A short block keeps its inline formatting (bold/links/…); a block
            # long enough to risk the texture ceiling is rendered as plain text
            # split into bounded chunks (markup can't be split mid-tag safely).
            if markup and len(text) <= self._MAX_LABEL_CHARS:
                column.append(self._note_label(markup=markup, text=text))
            else:
                for chunk in self._split_text(text, self._MAX_LABEL_CHARS):
                    column.append(self._note_label(text=chunk))
            rendered_any = True
        if not rendered_any:
            return status_page("accessories-text-editor-symbolic",
                               _("Empty page"), _("This page has no content."))
        column.set_margin_top(16)
        column.set_margin_bottom(24)
        column.set_margin_start(20)
        column.set_margin_end(20)
        return Gtk.ScrolledWindow(
            vexpand=True, hexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER, child=column)

    def _note_label(self, *, markup: str = "", text: str = "") -> Gtk.Label:
        label = Gtk.Label(xalign=0, wrap=True, selectable=True, hexpand=True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        # set_markup never raises on bad markup (it g_warns and blanks the
        # label), so validate first and fall back to plain text.
        if markup and self._valid_markup(markup):
            label.set_markup(markup)
            label.connect("activate-link", self._on_link_activated)
        else:
            label.set_text(text)
        label.add_css_class("body")
        return label

    @staticmethod
    def _split_text(text: str, limit: int) -> list[str]:
        """Split ``text`` into chunks of at most ``limit`` characters, breaking
        on a newline/space near the boundary so words stay intact."""
        if len(text) <= limit:
            return [text]
        chunks, start = [], 0
        while start < len(text):
            end = start + limit
            if end >= len(text):
                chunks.append(text[start:])
                break
            cut = max(text.rfind("\n", start, end), text.rfind(" ", start, end))
            if cut <= start:
                cut = end  # no break point — hard-split
            chunks.append(text[start:cut])
            start = cut + 1 if text[cut:cut + 1] in (" ", "\n") else cut
        return chunks

    # -- create / edit ----------------------------------------------------
    def _new_page(self) -> None:
        if not self._section_id:
            self._window.add_toast(_("Pick a section first"))
            return
        self._edit_page(None, "")

    def _edit_page(self, page, content_html: str = "") -> NoteEditorWindow:
        """Open the page editor in its own non-modal window (never an inline
        Notes-pane form: the navigation reloads swap ``_page_content`` and
        would destroy the editor mid-draft). Returns the window for tests."""
        editor = NoteEditorWindow(self, page, content_html)
        editor.present()
        return editor

    def _on_note_saved(self, team_id: str, section_id: str) -> None:
        """A NoteEditorWindow saved successfully: refresh the section on
        screen only if it is still the one saved into — never yank the Notes
        pane out from under a user who navigated away mid-save. (Notes reads
        aren't cached — every open refetches — so nothing else to drop.)"""
        if team_id == self._team_id and section_id == self._section_id:
            self._load_pages()

    # ------------------------------------------------------------------ #
    # Small shared widgets
    # ------------------------------------------------------------------ #
    @staticmethod
    def _clear_box(box: Gtk.Box) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    @staticmethod
    def _loading_row(text: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                   margin_top=10, margin_bottom=10, halign=Gtk.Align.CENTER)
        sp = Gtk.Spinner()
        sp.start()
        b.append(sp)
        b.append(Gtk.Label(label=text))
        row.set_child(b)
        return row

    @staticmethod
    def _message_row(text: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=False, selectable=False)
        lbl = Gtk.Label(label=text, wrap=True, justify=Gtk.Justification.CENTER,
                       margin_top=12, margin_bottom=12,
                       margin_start=10, margin_end=10)
        lbl.add_css_class("dim-label")
        row.set_child(lbl)
        return row
