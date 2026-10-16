# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Mail surface: a two-pane reader.

Left pane = a folder switcher + an email-style message list (plain ``Gtk.Label``s
so '&', '<' etc. are safe). Right pane = the selected message, rendered as real
HTML (see ``message_view``). Folders come from ``client.list_folders()``; each
folder's messages are cached independently (stale-while-revalidate).
"""

from __future__ import annotations

import re
from email.utils import getaddresses
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from ..core import mailtools
from ..core.mailtools import DEFAULT_SORT, group_threads
from .format import esc, sender_email, sender_name, short_time
from .source_nav import (
    SCOPE_HINT,
    SourceTabs,
    action_row,
    clear_listbox,
    data_rows,
    ellipsize_dropdown,
    friendly_error,
    invalidate_cached,
    move_selection,
    is_pinned,
    is_scope_error,
    message_row,
    patch_listbox,
    present_add_shared_dialog,
    run_async,
    toggle_pin,
)

_WS_RE = re.compile(r"\s+")


def _host(url: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(url or "").hostname or url


def signature_html(account) -> str:
    from .compose_view import signature_html as _sig

    return _sig(account)


def _oneline(text: str) -> str:
    """Collapse every run of whitespace (incl. \\r and unicode breaks) to one
    space so list labels never wrap to multiple lines."""
    return _WS_RE.sub(" ", text or "").strip()


def _merge_message_pages(existing: list, fresh: list) -> list:
    """Merge a freshly-fetched newest page into the loaded list by id.

    A live refresh only holds page 1, so replacing the list wholesale would
    drop every older message already paged in (the visible list snapped back
    to page one and the pagination cursor reset). The fresh page is
    authoritative for its own window — its copies replace the cached ones and
    brand-new mail lands on top — while cached mail older than the page's
    oldest entry is kept. Same semantics as chat_view._merge_chat_pages."""
    window_end = fresh[-1].get("received", "") if fresh else ""
    page_ids = {m.get("id") for m in fresh}
    older = [m for m in existing
             if m.get("id") not in page_ids
             and (m.get("received", "") or "") <= window_end]
    return list(fresh) + older


def _display_addr(name: str, addr: str) -> str:
    """``Name <addr>`` for an editable recipient field (quoted when the name
    holds separators; never RFC 2047-encoded like ``formataddr`` does)."""
    name = (name or "").strip()
    if not name or name.lower() == (addr or "").lower():
        return addr
    if any(ch in name for ch in ',;:<>@"()[]\\'):
        name = '"%s"' % name.replace("\\", "\\\\").replace('"', '\\"')
    return f"{name} <{addr}>"


def reply_defaults(msg: dict, me, reply_all: bool) -> tuple[str, str]:
    """The ``(to, cc)`` a reply/reply-all composer is prefilled with —
    Outlook/Gmail semantics: Reply goes to ``Reply-To`` when set, else the
    sender; replying to your OWN message goes to its original recipients;
    Reply all adds the original To (To) and Cc (Cc). ``me`` (one address or
    several — the account plus a shared mailbox) is never included; duplicates
    collapse. The user can edit both before sending."""
    mine = {m.lower() for m in ([me] if isinstance(me, str) else (me or [])) if m}
    sender = [a for _n, a in getaddresses([msg.get("from", "") or ""]) if a]
    from_me = any(a.lower() in mine for a in sender)
    if from_me:
        primary = [msg.get("to", "") or ""]
    else:
        primary = [msg.get("reply_to") or msg.get("from", "") or ""]
        if reply_all:
            primary.append(msg.get("to", "") or "")
    seen = set(mine)
    to, cc = [], []
    for bucket, values in ((to, primary),
                           (cc, [msg.get("cc", "") or ""] if reply_all else [])):
        for name, addr in getaddresses(values):
            if addr and "@" in addr and addr.lower() not in seen:
                seen.add(addr.lower())
                bucket.append(_display_addr(name, addr))
    return ", ".join(to), ", ".join(cc)


# The list filter switch (server-side where the provider allows).
_FILTERS = [("", _("All")), ("unread", _("Unread")), ("flagged", _("Flagged")),
            ("attachments", _("Has attachments"))]
# Outlook's Focused Inbox (Exchange's inferenceClassification), Microsoft only.
_FOCUSED_FILTERS = [("focused", _("Focused")), ("other", _("Other"))]

# Sort orders (Microsoft only — the Gmail API always lists newest first).
_SORTS = [("date", _("Newest First")), ("date_asc", _("Oldest First")),
          ("from", _("Sender")), ("subject", _("Subject")),
          ("importance", _("Importance"))]


class MailView(Adw.Bin):
    __gtype_name__ = "CloudyMailView"

    def __init__(self, window, account):
        super().__init__()
        self._window = window
        self._account = account
        # Work/school Microsoft accounts get three sources: Me / Teams / Shared.
        # Google and *personal* Microsoft accounts (no Teams/SharePoint/shared
        # mailboxes) only have their own mailbox ("me").
        self._is_ms = account.provider == "microsoft" and not account.is_personal
        self._source = "me"
        self._inbox_id = "INBOX" if account.provider == "google" else "inbox"
        # Start on the remembered folder for this account (survives account
        # switches), else the Inbox.
        self._folder_id = window.last_mail_folder(account.id) or self._inbox_id
        self._me_folders: list[dict] = []
        self._teams: list[dict] = []          # [{id, name}] (raw group ids)
        self._shared_folders: dict = {}        # address -> [folders]
        self._suppress = False
        self._open_mid = None
        self._open_msg = None     # full message dict shown in the reader
        self._messages_by_id: dict = {}
        self._rows_by_id: dict = {}
        self._next_token = None   # pagination cursor for the active folder
        self._more_row = None     # the "Load older" list row, when present
        self._loading_more = False
        self._query = ""          # live filter over loaded messages (type-ahead)
        self._search_query = ""   # committed server-side search (Enter); "" = browse
        self._filter_kind = ""    # "" | unread | flagged | attachments
        self._conv_cache: dict = {}  # conversation id -> rows (reader thread strip)
        self._filters = list(_FILTERS) + (
            _FOCUSED_FILTERS if account.provider == "microsoft" else [])
        # View options persisted in ~/.config/cloudy/mail-view.json.
        prefs = mailtools.load_mail_view_prefs()
        self._threaded = bool(prefs.get("threaded", False))
        self._expanded: set = set()          # conversation ids shown open
        self._list_messages: list = []       # what the list renders, in order
        self._sort = ((prefs.get("sort") or {}).get(account.id) or DEFAULT_SORT) \
            if self._can_sort() else DEFAULT_SORT
        if self._sort not in dict(_SORTS):
            self._sort = DEFAULT_SORT
        self._group_search_toasted = False  # group-mailbox Enter hint, shown once

        # -- left pane: source tabs + context/folder dropdowns + list ----
        self._ctx_dd = Gtk.DropDown(model=Gtk.StringList.new([]))
        self._ctx_dd.add_css_class("flat")
        self._ctx_dd.set_hexpand(True)
        ellipsize_dropdown(self._ctx_dd, _("Choose a mailbox"))
        self._ctx_dd.connect("notify::selected", self._on_ctx_changed)
        self._folder_dd = Gtk.DropDown(model=Gtk.StringList.new([_("Inbox")]))
        self._folder_dd.add_css_class("flat")
        self._folder_dd.set_hexpand(True)
        ellipsize_dropdown(self._folder_dd, _("Choose a folder"))
        self._folder_dd.connect("notify::selected", self._on_folder_changed)
        self._add_shared_btn = Gtk.Button(
            icon_name="list-add-symbolic", tooltip_text=_("Add a shared mailbox"))
        self._add_shared_btn.add_css_class("flat")
        self._add_shared_btn.connect("clicked", self._on_add_shared)
        self._star_btn = Gtk.Button(
            icon_name="non-starred-symbolic",
            tooltip_text=_("Pin this mailbox to the Dashboard"))
        self._star_btn.add_css_class("flat")
        self._star_btn.connect("clicked", self._on_star_clicked)
        self._ctx_current = None  # {"id", "name"} of the selected team/shared source
        # Folder management (new / rename / delete) for the personal mailbox.
        self._folder_menu_btn = Gtk.MenuButton(
            icon_name="folder-new-symbolic", tooltip_text=_("Manage folders"))
        self._folder_menu_btn.add_css_class("flat")
        self._folder_menu_btn.set_create_popup_func(self._build_folder_menu)

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.MULTIPLE,
                                 valign=Gtk.Align.START)
        self._list.add_css_class("navigation-sidebar")
        self._list.connect("row-activated", self._on_row_activated)
        # Outlook-style: ↑/↓ and ←/→ move + open in the reader; Shift+arrow or
        # Ctrl/Shift-click multi-selects; Delete trashes the selection; Ctrl+R
        # replies, Ctrl+N composes.
        self._list.connect("selected-rows-changed", self._on_selection_changed)
        self._list.set_filter_func(self._filter_row)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_list_key)
        self._list.add_controller(keys)
        # Double-click a message → pop it out into its own window (like a new
        # mail), so it can be read alongside the list. A passive observer (no
        # state claim) so single-click selection/activation is unaffected.
        dbl = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        dbl.connect("pressed", self._on_list_double)
        self._list.add_controller(dbl)
        # Right-click a message → context menu (unread / flag / move / trash).
        ctx = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        ctx.connect("pressed", self._on_list_context)
        self._list.add_controller(ctx)
        list_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         vexpand=True)
        list_scroll.set_child(self._list)
        # A plain click should select exactly one message (and clicking empty
        # space deselects); only Shift/Ctrl multi-selects. GtkListBox MULTIPLE
        # mode otherwise lets clicks accumulate, so on a bare primary press we
        # clear the selection (capture phase, before the listbox re-selects the
        # clicked row). A GestureClick only fires on button press — NOT on every
        # motion/scroll event — and DENIED lets selection proceed normally.
        click_capture = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click_capture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click_capture.connect("pressed", self._on_list_pressed)
        list_scroll.add_controller(click_capture)
        # Auto-load older messages when scrolled near the end (no button press).
        list_scroll.get_vadjustment().connect("value-changed", self._on_list_scrolled)
        # Floating "go to latest" button (newest mail is at the top), shown only
        # once the list is scrolled down a screenful.
        self._to_top_btn = Gtk.Button(
            icon_name="go-top-symbolic", tooltip_text=_("Go to latest"),
            halign=Gtk.Align.END, valign=Gtk.Align.END,
            margin_end=14, margin_bottom=14, visible=False)
        self._to_top_btn.add_css_class("circular")
        self._to_top_btn.add_css_class("osd")
        self._to_top_btn.connect("clicked", self._on_go_latest)
        self._list_overlay = Gtk.Overlay()
        self._list_overlay.set_child(list_scroll)
        self._list_overlay.add_overlay(self._to_top_btn)
        self._list_scroll = list_scroll

        compose_btn = Gtk.Button(
            icon_name="mail-message-new-symbolic", tooltip_text=_("New message"))
        compose_btn.connect("clicked", self._on_compose_clicked)
        # View options (sort, conversations) + mailbox settings (automatic
        # replies, rules/filters).
        self._view_menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic",
                                             tooltip_text=_("View and Settings"))
        self._view_menu_btn.set_create_popup_func(self._build_view_menu)

        sidebar_tb = Adw.ToolbarView()
        if self._is_ms:
            tabs = SourceTabs(self._on_source_changed)
            header = Adw.HeaderBar(
                show_start_title_buttons=False, show_end_title_buttons=False,
                show_back_button=False, title_widget=tabs)
            header.pack_start(compose_btn)
            header.pack_end(self._view_menu_btn)
            sidebar_tb.add_top_bar(header)
            bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                          margin_top=6, margin_bottom=6, margin_start=10, margin_end=10)
            bar.append(self._ctx_dd)
            bar.append(self._folder_dd)
            bar.append(self._folder_menu_btn)
            bar.append(self._star_btn)
            bar.append(self._add_shared_btn)
            sidebar_tb.add_top_bar(bar)
        else:
            # An Adw.HeaderBar centres its title widget and caps it at the
            # natural width, so a dropdown placed there never spans the column.
            # Mirror the Microsoft layout: compose in the header, and the folder
            # dropdown in its own full-width bar below.
            header = Adw.HeaderBar(
                show_start_title_buttons=False, show_end_title_buttons=False,
                show_back_button=False)
            header.pack_start(compose_btn)
            header.pack_end(self._view_menu_btn)
            sidebar_tb.add_top_bar(header)
            bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
                          margin_top=6, margin_bottom=6, margin_start=10, margin_end=10)
            bar.append(self._folder_dd)
            bar.append(self._folder_menu_btn)
            sidebar_tb.add_top_bar(bar)
        self._search = Gtk.SearchEntry(
            placeholder_text=_("Filter — press Enter to search the server"),
            hexpand=True)
        self._search.connect("search-changed", self._on_search_changed)
        # Enter searches the whole folder server-side (finds mail not yet loaded).
        self._search.connect("activate", self._on_search_activate)
        search_bar = Gtk.Box(margin_top=6, margin_bottom=6, spacing=6,
                            margin_start=10, margin_end=10)
        search_bar.append(self._search)
        # All / Unread / Flagged / Has attachments — fetched server-side.
        self._filter_dd = Gtk.DropDown(
            model=Gtk.StringList.new([label for _k, label in self._filters]),
            tooltip_text=_("Show only…"))
        self._filter_dd.add_css_class("flat")
        self._filter_dd.connect("notify::selected", self._on_filter_changed)
        search_bar.append(self._filter_dd)
        sidebar_tb.add_top_bar(search_bar)
        sidebar_tb.set_content(self._list_overlay)
        sidebar_page = Adw.NavigationPage(title=_("Mail"), tag="messages")
        sidebar_page.set_child(sidebar_tb)

        # -- right pane: the reading area --------------------------------
        self._reader = Adw.Bin()
        self._reader.set_child(self._reader_placeholder(
            "mail-unread-symbolic", _("No message selected"),
            _("Pick an email from the list to read it here."),
        ))
        content_header = Adw.HeaderBar(
            show_start_title_buttons=False, show_end_title_buttons=False,
        )
        self._delete_btn = Gtk.Button(
            icon_name="user-trash-symbolic", tooltip_text=_("Move to Trash"),
            sensitive=False,
        )
        self._delete_btn.connect("clicked", self._on_delete_clicked)
        # Overflow menu for the open message (unread, flag, move, junk,
        # categories/labels, save as .eml, pop out) — built on open.
        self._more_btn = Gtk.MenuButton(icon_name="view-more-symbolic",
                                        tooltip_text=_("More actions"),
                                        sensitive=False)
        self._more_btn.set_create_popup_func(self._build_more_menu)
        content_header.pack_end(self._more_btn)
        content_header.pack_end(self._delete_btn)
        # Adwaita ships no archive glyph — a text button reads clearer than
        # a borrowed folder icon.
        self._archive_btn = Gtk.Button(
            label=_("Archive"), tooltip_text=_("Archive (E)"), sensitive=False)
        self._archive_btn.connect("clicked", self._on_archive_clicked)
        content_header.pack_end(self._archive_btn)
        self._reply_btn = Gtk.Button(
            icon_name="mail-reply-sender-symbolic", tooltip_text=_("Reply"),
            sensitive=False,
        )
        self._reply_btn.connect("clicked", self._on_reply_clicked)
        content_header.pack_start(self._reply_btn)
        self._reply_all_btn = Gtk.Button(
            icon_name="mail-reply-all-symbolic", tooltip_text=_("Reply all"),
            sensitive=False,
        )
        self._reply_all_btn.connect("clicked", self._on_reply_all_clicked)
        content_header.pack_start(self._reply_all_btn)
        self._forward_btn = Gtk.Button(
            icon_name="mail-forward-symbolic", tooltip_text=_("Forward"),
            sensitive=False,
        )
        self._forward_btn.connect("clicked", self._on_forward_clicked)
        content_header.pack_start(self._forward_btn)
        content_tb = Adw.ToolbarView()
        content_tb.add_top_bar(content_header)
        content_tb.set_content(self._reader)
        content_page = Adw.NavigationPage(title=_("Message"), tag="reader")
        content_page.set_child(content_tb)

        self._split = Adw.NavigationSplitView(
            min_sidebar_width=300, max_sidebar_width=460, sidebar_width_fraction=0.36,
        )
        self._split.set_sidebar(sidebar_page)
        self._split.set_content(content_page)
        self.set_child(self._split)

        self._ctx_items: list = []
        self._folder_items: list = []
        self._has_data = False
        self._update_source_ui()
        self._show_cached_or_placeholder()
        self._load_async()
        self._load_folders_async()

    # -- cache key per folder --------------------------------------------
    def _cache_key(self) -> str:
        return f"{self._account.id}:messages:{self._folder_id}"

    def _list_filter(self) -> str:
        """The server-side filter for the active view: the "Unread" virtual
        folder IS the inbox filtered to unread; group threads can't filter."""
        if self._folder_id == "unread":
            return "unread"
        if str(self._folder_id).startswith("group:"):
            return ""
        return self._filter_kind

    def _transient(self) -> bool:
        """Search results and filtered views aren't cached as the folder."""
        return bool(self._search_query) or self._sorted() or (
            bool(self._filter_kind) and self._folder_id != "unread")

    def _can_sort(self) -> bool:
        return self._account.provider == "microsoft"

    def _sorted(self) -> bool:
        """A non-default sort order is active (Microsoft only)."""
        return self._can_sort() and self._sort != DEFAULT_SORT

    def _page_kwargs(self) -> dict:
        kw: dict = {"query": self._search_query}
        flt = self._list_filter()
        if flt:
            kw["filter_kind"] = flt
        if self._sorted() and not str(self._folder_id).startswith("group:"):
            kw["sort"] = self._sort
        return kw

    def _on_filter_changed(self, dropdown, _pspec) -> None:
        idx = dropdown.get_selected()
        kind = self._filters[idx][0] if 0 <= idx < len(self._filters) else ""
        if kind == self._filter_kind:
            return
        self._filter_kind = kind
        self._has_data = False
        self._next_token = None
        if self._transient():
            self._set_placeholder(_("Loading…"))
        else:
            self._show_cached_or_placeholder()
        self._load_async()
        self._list.invalidate_filter()

    def _show_cached_or_placeholder(self) -> bool:
        """Render cached messages if any; return True if they were fresh."""
        self._has_data = False
        self._next_token = None  # unknown until a live fetch returns the cursor
        if self._transient():
            # A filtered view isn't the cached folder — don't flash the
            # unfiltered list before the filtered page arrives.
            self._set_placeholder(_("Loading mail…"))
            return False
        cached = self._window.get_application().cache.get(self._cache_key())
        if cached is not None:
            self._render(cached[0])  # show cached instantly
            return bool(cached[1])  # fresh enough → caller may skip the fetch
        self._set_placeholder(_("Loading mail…"))
        return False

    # -- helpers ----------------------------------------------------------
    def _clear(self) -> None:
        clear_listbox(self._list)
        # The rows are gone — drop the handles to them too, or the next
        # _render/_sync_more_row removes a detached row (Gtk-CRITICAL) and
        # delete/move look up rows that are no longer in the list.
        self._more_row = None
        self._rows_by_id = {}

    def _set_placeholder(self, text: str) -> None:
        self._clear()
        self._list.append(message_row(text))

    def _reauth_prompt(self) -> None:
        """Show the re-sign-in call-to-action (token lacks the shared scope)."""
        self._clear()
        self._list.append(action_row(
            SCOPE_HINT, _("Sign In Again"),
            lambda: self._window.sign_in_account(self._account)))

    def _reader_placeholder(self, icon: str, title: str, description: str) -> Gtk.Widget:
        # StatusPage parses only the DESCRIPTION as Pango markup (the title is
        # plain text — escaping it would show a literal "&amp;"); one caller
        # passes a raw API error string (may contain < or &).
        return Adw.StatusPage(icon_name=icon, title=title,
                              description=esc(description))

    def _reader_loading(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                      hexpand=True, vexpand=True)
        spinner = Gtk.Spinner(width_request=32, height_request=32)
        spinner.start()
        box.append(spinner)
        label = Gtk.Label(label=_("Opening…"))
        label.add_css_class("dim-label")
        box.append(label)
        return box

    # -- sources (Me / Teams / Shared) -----------------------------------
    def _shared_addresses(self) -> list:
        return list(self._account.shared_mailboxes or [])

    @staticmethod
    def _label(f) -> str:
        unread = f.get("unread", 0)
        return f"{f['name']} ({unread})" if unread else f["name"]

    def _load_folders_async(self) -> None:
        """Load the Me folders and (for Microsoft) the Teams list up front."""
        def work():
            from .clients import build_account_client

            try:
                client = build_account_client(self._window.get_application(), self._account)
                folders = client.list_folders()
            except Exception as exc:  # noqa: BLE001
                # The error rides in the result (not as run_async's error) so a
                # FAILED fetch stays distinguishable from an empty folder list.
                return [], [], exc
            teams = []
            if self._is_ms and hasattr(client, "list_groups"):
                try:
                    teams = client.list_groups()
                except Exception:  # noqa: BLE001 - needs Group.Read.All consent
                    teams = []
            return folders, teams, None

        run_async(work, lambda res, _error:
                  self._on_sources_loaded(*(res or ([], [], None))))

    def _on_sources_loaded(self, folders, teams, error=None) -> bool:
        self._me_folders = folders
        self._teams = teams
        # If we're showing the source the data belongs to, refresh its dropdowns.
        if self._source == "me":
            if error is not None:
                # A failed folder fetch must not masquerade as an empty mailbox
                # (which would prepend the "Unread" virtual folder and
                # auto-select it): keep whatever is on screen and surface the
                # failure — the inline "Re-sign in" row for a stale scope.
                if self._has_data:
                    self._window.add_toast(
                        _("Couldn't load folders: %s") % friendly_error(error))
                    return False
                self._folder_dd.set_sensitive(False)
                if is_scope_error(str(error)):
                    self._reauth_prompt()
                else:
                    self._set_placeholder(
                        _("Couldn't load folders: %s") % friendly_error(error))
                return False
            self._populate_folders(self._me_folders, initial=True)
        elif self._source == "teams":
            self._populate_context()
        return False

    def _update_source_ui(self) -> None:
        """Show the right dropdowns/buttons for the active source."""
        if not self._is_ms:
            return
        self._ctx_dd.set_visible(self._source in ("teams", "shared"))
        self._folder_dd.set_visible(self._source in ("me", "shared"))
        self._add_shared_btn.set_visible(self._source == "shared")
        self._folder_menu_btn.set_visible(self._source == "me")
        if self._source == "me":
            self._ctx_current = None
        self._update_star()

    def _on_source_changed(self, source) -> None:
        if source == self._source:
            return
        self._source = source
        self._update_source_ui()
        if source == "me":
            self._populate_folders(self._me_folders)
        else:
            self._populate_context()

    def _populate_context(self) -> None:
        """Fill the context dropdown (teams list or shared-mailbox list)."""
        if self._source == "teams":
            items = [{"id": t["id"], "name": t["name"]} for t in self._teams]
            empty = _("No group mailboxes.")
        else:
            items = [{"id": a, "name": a} for a in self._shared_addresses()]
            empty = _("Add a shared mailbox with +.")
        self._ctx_items = items
        self._suppress = True
        self._ctx_dd.set_model(Gtk.StringList.new([i["name"] for i in items] or [_("None")]))
        self._ctx_dd.set_sensitive(bool(items))
        self._ctx_dd.set_selected(0)
        self._suppress = False
        if not items:
            self._folder_dd.set_visible(False)
            self._set_placeholder(empty)
            return
        self._on_ctx_changed(self._ctx_dd, None)

    def _on_ctx_changed(self, dropdown, _pspec) -> None:
        if self._suppress:
            return
        idx = dropdown.get_selected()
        items = getattr(self, "_ctx_items", [])
        if not (0 <= idx < len(items)):
            return
        self._ctx_current = items[idx]
        self._update_star()
        if self._source == "teams":
            self._select_folder(f"group:{items[idx]['id']}")
        else:  # shared: load that mailbox's folders into the folder dropdown
            self._load_shared_folders(items[idx]["id"])

    # -- pin (star) the current team/shared mailbox ----------------------
    def _update_star(self) -> None:
        active = self._source in ("teams", "shared") and self._ctx_current is not None
        self._star_btn.set_visible(active)
        if not active:
            return
        pinned = is_pinned(self._account, "mail", self._source, self._ctx_current["id"])
        self._star_btn.set_icon_name("starred-symbolic" if pinned else "non-starred-symbolic")

    def _on_star_clicked(self, _btn) -> None:
        if self._ctx_current is None:
            return
        toggle_pin(self._window, self._account, kind="mail", source=self._source,
                   sid=self._ctx_current["id"], name=self._ctx_current["name"])
        self._update_star()

    def _populate_folders(self, folders, *, initial: bool = False) -> None:
        # The "Me" mailbox leads with Inbox, then an "Unread" virtual folder
        # (the inbox filtered to unread), then the remaining folders.
        if self._source == "me":
            # Identify the inbox by its locale-independent well-known name (the
            # Graph id is opaque) or, for Gmail, by its "INBOX" label id.
            inbox = next(
                (f for f in folders
                 if (f.get("well_known") or "") == "inbox"
                 or str(f.get("id", "")).lower() == self._inbox_id.lower()), None)
            if inbox is not None and inbox.get("id"):
                # Capture the REAL inbox id (opaque on Graph): the unread-badge
                # guards compare against it, and the literal "inbox" only ever
                # matched Gmail's label id — so reading/deleting from the MS
                # Inbox never decremented the badge. "unread" still works via
                # _fetch_folder(); Gmail keeps its "INBOX" id.
                self._inbox_id = str(inbox["id"])
            inbox_unread = inbox.get("unread", 0) if inbox else 0
            unread_folder = {"id": "unread", "name": _("Unread"), "unread": inbox_unread}
            rest = [f for f in folders if f is not inbox]
            folders = ([inbox] if inbox else []) + [unread_folder] + rest
        self._folder_items = folders
        self._suppress = True
        self._folder_dd.set_model(
            Gtk.StringList.new([self._label(f) for f in folders] or [_("None")]))
        self._folder_dd.set_sensitive(bool(folders))
        idx = next((i for i, f in enumerate(folders)
                    if f.get("id") == self._folder_id), 0)
        self._folder_dd.set_selected(idx)
        self._suppress = False
        if not folders:
            self._set_placeholder(_("No folders."))
            return
        fid = folders[idx].get("id", "")
        if not (initial and fid == self._folder_id):
            self._select_folder(fid)

    def _on_folder_changed(self, dropdown, _pspec) -> None:
        if self._suppress:
            return
        folders = getattr(self, "_folder_items", [])
        idx = dropdown.get_selected()
        if 0 <= idx < len(folders) and folders[idx].get("id") != self._folder_id:
            self._select_folder(folders[idx].get("id", ""))

    def _load_shared_folders(self, address) -> None:
        cached = self._shared_folders.get(address)
        if cached is not None:
            self._populate_folders(cached)
            return
        self._set_placeholder(_("Loading folders…"))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_shared_folders(address)

        run_async(work, lambda folders, error: self._on_shared_folders(address, folders, error))

    def _on_shared_folders(self, address, folders, error) -> bool:
        if not error and folders:
            self._shared_folders[address] = folders
        # Only act on a reply for the shared mailbox that's STILL selected — a
        # slower reply (success OR failure) for a mailbox the user already
        # switched away from must not overwrite / disable the current one.
        current = (self._ctx_current or {}).get("id")
        if self._source != "shared" or address != current:
            return False
        if is_scope_error(error):
            self._reauth_prompt()
            self._folder_dd.set_sensitive(False)
            return False
        if error or not folders:
            self._set_placeholder(
                _("Couldn't open %(addr)s: %(err)s") % {
                    "addr": address, "err": friendly_error(error)}
                if error else _("No folders in %s.") % address
            )
            self._folder_dd.set_sensitive(False)
            return False
        self._populate_folders(folders)
        return False

    def _on_add_shared(self, _btn) -> None:
        present_add_shared_dialog(
            self._window, self._account, lambda _addr: self._populate_context())

    def _select_folder(self, fid) -> None:
        self._folder_id = fid
        # A folder switch leaves search mode and clears the box.
        self._search_query = ""
        self._query = ""
        if self._search.get_text():
            self._search.set_text("")
        if self._source == "me":  # remember the Me-mailbox folder per account
            self._window.remember_mail_folder(self._account.id, fid)
        # "Unread" IS a filter and group threads can't be filtered.
        self._filter_dd.set_sensitive(
            fid != "unread" and not str(fid).startswith("group:"))
        # Always revalidate (even on a fresh cache) so the pagination cursor for
        # this folder is populated and the "Load older" row can appear.
        self._show_cached_or_placeholder()
        self._load_async()
        self._list.invalidate_filter()  # apply/clear the Unread filter

    # -- loading ----------------------------------------------------------
    def _fetch_folder(self) -> str:
        """The real folder to hit — the inbox for the "Unread" virtual folder."""
        return self._inbox_id if self._folder_id == "unread" else self._folder_id

    def _view_key(self):
        """Identity of what the list shows (folder + search + filter): a
        response for any other view is stale."""
        return (self._folder_id, self._search_query, self._list_filter(),
                self._sort)

    def _load_async(self) -> None:
        folder_id = self._folder_id  # logical (may be "unread")
        fetch = self._fetch_folder()
        query = self._search_query
        view = self._view_key()
        transient = self._transient()
        kwargs = self._page_kwargs()

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_messages_page(fetch, **kwargs)

        run_async(work, lambda result, error: self._on_loaded(
            folder_id, query, result, error, view=view, transient=transient))

    def _on_loaded(self, folder_id, query, result, error, *, view=None,
                   transient=None) -> bool:
        # Ignore responses that no longer match the active folder/search/filter.
        if view is None:
            view = (folder_id, query, self._list_filter(), self._sort)
        if transient is None:
            transient = bool(query)
        stale = view != self._view_key()
        if error:
            # Never cache errors; keep any cached list on screen and only
            # surface the error if the active view has nothing to show.
            if not stale and not self._has_data:
                if is_scope_error(error):
                    self._reauth_prompt()
                else:
                    self._set_placeholder(
                        _("Couldn't load mail: %s") % friendly_error(error))
            return False
        messages, next_token = result
        # Only the plain folder listing is cached; search/filter results are
        # transient.
        if not transient:
            # Merge the fresh newest page into the cached list instead of
            # replacing it: "Load older" pages live in the cache too, and a
            # live refresh used to clobber them (the visible list snapped back
            # to page one and the pagination cursor reset).
            cache = self._window.get_application().cache
            key = f"{self._account.id}:messages:{folder_id}"
            cached = cache.get(key)
            merged = _merge_message_pages(list(cached[0]) if cached else [], messages)
            cache.set(key, merged)
            if not stale:
                # Adopt the page cursor only when no older pages are held —
                # resetting it would make "Load older" re-fetch loaded mail.
                if len(merged) == len(messages) or self._next_token is None:
                    self._next_token = next_token
                self._render(merged)
            return False
        if not stale:
            self._next_token = next_token
            self._render(messages)
        return False

    def _render(self, messages) -> None:
        # A live-refresh re-render (the page-1 merge) must not move the list:
        # anchor the scroll by its distance from the BOTTOM, so rows prepended
        # above the viewport push it down instead of shuffling what's on
        # screen (the same trick teams_view's conversation render uses). At
        # the top (newest mail) there's nothing to hold — new messages should
        # appear. First renders (`_has_data` False) always start at the top.
        adj = self._list_scroll.get_vadjustment()
        anchor = (None if not self._has_data or adj.get_value() < 48
                  else adj.get_upper() - adj.get_value())
        if self._more_row is not None:
            self._list.remove(self._more_row)
            self._more_row = None
        self._list_messages = list(messages or [])
        if not messages:
            self._messages_by_id = {}
            self._rows_by_id = {}
            self._set_placeholder(
                _("No messages match “%s”.") % self._search_query
                if self._search_query else _("This folder is empty."))
            self._has_data = False
            return
        if not self._has_data:
            clear_listbox(self._list)
        if self._threaded:
            self._render_threads(messages)
        else:
            selected = [r._mid for r in self._list.get_selected_rows()
                        if getattr(r, "_mid", None)]

            def factory(msg):
                return self._mail_row(msg)

            def update(row, msg):
                self._update_mail_row(row, msg)

            self._rows_by_id = patch_listbox(
                self._list, messages, lambda m: m["id"], factory, update,
                selection=selected,
            )
        self._messages_by_id = {m["id"]: m for m in messages}
        self._has_data = True
        self._sync_more_row()
        if anchor is not None:
            # After the next layout pass grows the list, put the viewport back
            # the same distance from the bottom.
            GLib.idle_add(self._restore_scroll, anchor)

    # -- threaded (conversation) list ------------------------------------
    def _render_threads(self, messages) -> None:
        """Patch the list to ``group_threads`` items: one head row per
        conversation (newest message + a count badge + an expander), its
        older loaded messages as indented child rows when expanded. Keys are
        ``thread:<cid>`` for heads and message ids otherwise, so live
        refreshes and "Load older" stay incremental."""
        selected = [getattr(r, "_patch_key", None)
                    for r in self._list.get_selected_rows()]
        items = group_threads(messages, self._expanded)

        def factory(item):
            row = Gtk.ListBoxRow(activatable=True)
            self._update_mail_row(row, item["msg"], create=True, item=item)
            return row

        def update(row, item):
            self._update_mail_row(row, item["msg"], item=item)

        rows = patch_listbox(self._list, items, lambda i: i["key"], factory,
                             update, selection=[k for k in selected if k])
        self._rows_by_id = {}
        for item in items:
            row = rows[item["key"]]
            for mid in item.get("mids") or [item["msg"]["id"]]:
                # A collapsed thread's older messages resolve to its head.
                self._rows_by_id.setdefault(mid, row)
            self._rows_by_id[item["msg"]["id"]] = row

    def _rerender(self) -> None:
        if self._list_messages:
            self._render(list(self._list_messages))

    def _toggle_thread(self, cid: str) -> None:
        if cid in self._expanded:
            self._expanded.discard(cid)
        else:
            self._expanded.add(cid)
        self._rerender()

    def _set_threaded(self, threaded: bool) -> None:
        if threaded == self._threaded:
            return
        self._threaded = threaded
        prefs = mailtools.load_mail_view_prefs()
        prefs["threaded"] = threaded
        mailtools.store_mail_view_prefs(prefs)
        messages = list(self._list_messages)
        self._has_data = False  # the row keys change: rebuild from scratch
        if messages:
            self._render(messages)

    def _set_sort(self, key: str) -> None:
        if key == self._sort or not self._can_sort():
            return
        self._sort = key
        prefs = mailtools.load_mail_view_prefs()
        sorts = dict(prefs.get("sort") or {})
        sorts[self._account.id] = key
        prefs["sort"] = sorts
        mailtools.store_mail_view_prefs(prefs)
        self._has_data = False
        self._next_token = None
        self._show_cached_or_placeholder()
        self._load_async()

    def _build_view_menu(self, button) -> None:
        pop = Gtk.Popover(has_arrow=False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=6, margin_bottom=6, margin_start=6,
                      margin_end=6)
        if self._can_sort():
            head = Gtk.Label(label=_("Sort By"), xalign=0, margin_start=6)
            head.add_css_class("heading")
            box.append(head)
            group = None
            for key, label in _SORTS:
                check = Gtk.CheckButton(label=label, active=key == self._sort)
                if group is None:
                    group = check
                else:
                    check.set_group(group)
                check.connect("toggled", lambda b, k=key: b.get_active() and (
                    pop.popdown(), self._set_sort(k)))
                box.append(check)
            box.append(Gtk.Separator(margin_top=4, margin_bottom=4))
        threads = Gtk.CheckButton(label=_("Group by Conversation"),
                                  active=self._threaded)
        threads.connect("toggled", lambda b: self._set_threaded(b.get_active()))
        box.append(threads)
        box.append(Gtk.Separator(margin_top=4, margin_bottom=4))
        rules_label = (_("Rules…") if self._account.provider == "microsoft"
                       else _("Filters…"))
        for label, cb in ((_("Automatic Replies…"), self._open_auto_replies),
                          (rules_label, self._open_rules)):
            btn = Gtk.Button(label=label)
            btn.add_css_class("flat")
            btn.get_child().set_halign(Gtk.Align.START)
            btn.connect("clicked", lambda _b, c=cb: (pop.popdown(), c()))
            box.append(btn)
        pop.set_child(box)
        button.set_popover(pop)

    def _open_auto_replies(self) -> None:
        from .mail_settings import AutoReplyWindow

        AutoReplyWindow(self._window, self._account).present()

    def _open_rules(self) -> None:
        from .mail_settings import MailRulesWindow

        MailRulesWindow(self._window, self._account).present()

    def _restore_scroll(self, anchor: float) -> bool:
        adj = self._list_scroll.get_vadjustment()
        adj.set_value(max(0.0, adj.get_upper() - anchor))
        return False

    # -- pagination ("Load older messages") -------------------------------
    def _sync_more_row(self) -> None:
        """Add/remove the trailing "Load older" row to match the cursor."""
        if self._more_row is not None:
            self._list.remove(self._more_row)
            self._more_row = None
        if self._next_token:
            self._more_row = self._make_more_row()
            self._list.append(self._more_row)

    def _make_more_row(self) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=True, selectable=False)
        row._more = True
        label = _("Loading…") if self._loading_more else _("Load older messages")
        lbl = Gtk.Label(label=label, margin_top=10, margin_bottom=10)
        lbl.add_css_class("dim-label")
        row.set_child(lbl)
        return row

    def _load_more(self) -> None:
        token = self._next_token
        fetch = self._fetch_folder()
        view = self._view_key()
        transient = self._transient()
        kwargs = self._page_kwargs()
        if not token or self._loading_more:
            return
        self._loading_more = True
        if self._more_row is not None:  # reflect the spinner-y state
            idx = self._more_row.get_index()
            self._list.remove(self._more_row)
            self._more_row = self._make_more_row()
            self._list.insert(self._more_row, idx)

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_messages_page(fetch, page_token=token, **kwargs)

        run_async(work, lambda result, error: self._on_more(
            view, transient, result, error))

    def _on_more(self, view, transient, result, error) -> bool:
        self._loading_more = False
        if error or view != self._view_key():
            self._sync_more_row()  # restore the button (drop the loading state)
            if error:
                self._window.add_toast(_("Couldn't load more: %s") % friendly_error(error))
            return False
        messages, next_token = result
        self._next_token = next_token
        # Append to the visible list. The plain folder listing also extends its
        # cached page; search/filter results are transient and never cached.
        if transient:
            existing = set(self._messages_by_id)
            new = [m for m in messages if m.get("id") not in existing]
        else:
            cache = self._window.get_application().cache
            cached = cache.get(self._cache_key())
            base = list(cached[0]) if cached else []
            existing = {m.get("id") for m in base}
            new = [m for m in messages if m.get("id") not in existing]
            cache.set(self._cache_key(), base + new)
        if self._more_row is not None:
            self._list.remove(self._more_row)
            self._more_row = None
        if self._threaded:
            self._render(list(self._list_messages) + new)
            return False
        self._list_messages.extend(new)
        for msg in new:
            row = self._mail_row(msg)
            # Key the row like patch_listbox does, or the next live refresh
            # treats it as foreign: the message would get a second (duplicate)
            # row and this one would drift out of order.
            row._patch_key = msg["id"]
            self._list.append(row)
            self._messages_by_id[msg["id"]] = msg
            self._rows_by_id[msg["id"]] = row
        self._sync_more_row()
        return False

    # -- keyboard shortcuts (Outlook-style) -------------------------------
    def _on_list_key(self, _ctrl, keyval, _code, state) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval in (Gdk.KEY_Up, Gdk.KEY_Left):
            self._nav(-1, extend=shift)
            return True
        if keyval in (Gdk.KEY_Down, Gdk.KEY_Right):
            self._nav(+1, extend=shift)
            return True
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            self._on_delete_clicked(None)
            return True
        if ctrl and keyval == Gdk.KEY_a:  # select all messages
            for row in self._message_rows():
                self._list.select_row(row)
            return True
        if ctrl and keyval in (Gdk.KEY_r, Gdk.KEY_R) and self._open_msg:
            # _open_msg (not _open_mid): a reply fired while the body is still
            # loading would be built from the list row's bare display name.
            # Ctrl+Shift+R = Reply all (Outlook).
            if shift and not str(self._open_mid).startswith("group:"):
                self._on_reply_all_clicked(None)
            else:
                self._on_reply_clicked(None)
            return True
        if ctrl and keyval == Gdk.KEY_n:
            self._on_compose_clicked(None)
            return True
        if ctrl and keyval == Gdk.KEY_f:  # GNOME convention: find
            self._search.grab_focus()
            return True
        if ctrl and keyval == Gdk.KEY_p and self._open_msg:
            self._print_open()
            return True
        targets = self._selected_mids() or (
            [self._open_mid] if self._open_mid else [])
        targets = [m for m in targets if not str(m).startswith("group:")]
        if not targets:
            return False
        # Geary: Ctrl+I read, Ctrl+U unread (Ctrl+Q stays the app's Quit);
        # Outlook: Insert flag, Ctrl+Shift+V move; Gmail/Outlook-web: E archive.
        if ctrl and keyval in (Gdk.KEY_i, Gdk.KEY_I) and not shift:
            self._set_read_many(targets, True)
            return True
        if ctrl and keyval == Gdk.KEY_u:
            self._set_read_many(targets, False)
            return True
        if keyval == Gdk.KEY_Insert:
            msgs = [self._messages_by_id.get(m) or {} for m in targets]
            self._set_flag_many(targets, not all(m.get("starred") for m in msgs))
            return True
        if ctrl and shift and keyval in (Gdk.KEY_v, Gdk.KEY_V):
            self._move_dialog(targets)
            return True
        if not ctrl and keyval in (Gdk.KEY_e, Gdk.KEY_E) and self._can_archive():
            self._archive(targets)
            return True
        return False

    # -- search -----------------------------------------------------------
    # Two layers: typing instantly filters the already-loaded list; pressing
    # Enter runs a server-side search across the whole folder (catches mail not
    # loaded yet). Clearing the box returns to the plain folder listing.
    def _on_search_changed(self, entry) -> None:
        text = entry.get_text().strip()
        if not text and self._search_query:
            # Box cleared while showing server results → back to the folder.
            self._search_query = ""
            self._query = ""
            self._show_cached_or_placeholder()
            self._load_async()
            return
        self._query = text.lower()
        self._list.invalidate_filter()

    def _on_search_activate(self, entry) -> None:
        if str(self._folder_id).startswith("group:"):
            # Server-side search only works on real folders; group mailboxes
            # (conversation threads) ignore the query — a silent no-op. Local
            # filtering still applies; say so once instead of "Searching…".
            if not self._group_search_toasted:
                self._group_search_toasted = True
                self._window.add_toast(
                    _("Search isn't available for group mailboxes"))
            return
        text = entry.get_text().strip()
        if not text or text == self._search_query:
            return
        self._search_query = text
        self._query = ""  # server results must not be hidden by the live filter
        self._has_data = False
        self._next_token = None
        self._set_placeholder(_("Searching…"))
        self._load_async()

    def _filter_row(self, row) -> bool:
        unread_only = self._list_filter() == "unread"
        search = getattr(row, "_search", None)
        if search is None:  # non-message rows (placeholders, "Load older",
            # "Re-sign in") — filtered by the live query only, NOT by the
            # Unread view, so error/recovery rows stay reachable there.
            return not self._query
        # A message read in the Unread view stays listed while it's open
        # (Outlook does the same) — it used to vanish from under the cursor
        # the moment the reader marked it read.
        if unread_only and not getattr(row, "_unread", False) \
                and getattr(row, "_mid", None) != self._open_mid:
            return False
        if self._query and self._query not in search:
            return False
        return True

    def _refresh_row(self, mid, msg) -> None:
        """Refresh a single row in place (e.g. after marking it read). Must
        reuse the existing widget: a swapped-in replacement would lose its
        ``_patch_key``, so the next patch_listbox pass (live refresh) would
        treat the message as missing and add a duplicate row for it."""
        if self._threaded:
            self._rerender()  # a head row summarises several messages
            return
        row = self._rows_by_id.get(mid)
        if row is None:
            return
        self._update_mail_row(row, msg)

    # -- a single email row (plain Gtk.Labels: no markup parsing) ---------
    def _mail_row(self, msg) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(activatable=True)
        self._update_mail_row(row, msg, create=True)
        return row

    def _update_mail_row(self, row: Gtk.ListBoxRow, msg: dict,
                         create: bool = False, item: dict | None = None) -> None:
        unread = not msg.get("is_read", True)
        sender = _oneline(sender_name(msg.get("from", ""))) or _("Unknown sender")
        subject = _oneline(msg.get("subject", "")) or _("(no subject)")
        preview = _oneline(msg.get("preview", ""))

        row._mid = msg["id"]
        row._search = f"{sender} {subject} {preview}".lower()
        row._unread = unread

        if create:
            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10,
                           margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
            row.set_child(hbox)
            row._hbox = hbox
            # Conversation expander (threaded list heads only).
            expander = Gtk.Button(icon_name="pan-end-symbolic", visible=False,
                                  valign=Gtk.Align.CENTER,
                                  tooltip_text=_("Show the conversation"))
            expander.add_css_class("flat")
            expander.add_css_class("circular")
            expander.connect("clicked", lambda _b, r=row: self._toggle_thread(
                getattr(r, "_thread_cid", "")))
            hbox.append(expander)
            row._expander = expander

            dot = Gtk.Image.new_from_icon_name(
                "mail-unread-symbolic" if unread else "mail-read-symbolic"
            )
            dot.set_valign(Gtk.Align.CENTER)
            if not unread:
                dot.add_css_class("dim-label")
            hbox.append(dot)
            row._dot = dot

            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            hbox.append(body)

            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            body.append(top)
            sender_lbl = Gtk.Label(label=sender, xalign=0, hexpand=True,
                                   ellipsize=Pango.EllipsizeMode.END)
            sender_lbl.add_css_class("heading" if unread else "body")
            top.append(sender_lbl)
            row._sender_lbl = sender_lbl
            count_lbl = Gtk.Label(visible=False, valign=Gtk.Align.CENTER)
            count_lbl.add_css_class("cloudy-badge")
            count_lbl.add_css_class("cloudy-thread-count")
            count_lbl.add_css_class("numeric")
            top.append(count_lbl)
            row._count_lbl = count_lbl
            time_lbl = Gtk.Label(label=short_time(msg.get("received", "")), xalign=1)
            time_lbl.add_css_class("dim-label")
            time_lbl.add_css_class("caption")
            top.append(time_lbl)
            row._time_lbl = time_lbl

            subj_lbl = Gtk.Label(label=subject, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            if unread:
                subj_lbl.add_css_class("heading")
            body.append(subj_lbl)
            row._subj_lbl = subj_lbl

            if preview:
                prev_lbl = Gtk.Label(label=preview, xalign=0, ellipsize=Pango.EllipsizeMode.END)
                prev_lbl.add_css_class("dim-label")
                prev_lbl.add_css_class("caption")
                body.append(prev_lbl)
                row._prev_lbl = prev_lbl
            else:
                row._prev_lbl = None

            flags = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                            valign=Gtk.Align.CENTER)
            row._flags = flags
            hbox.append(flags)
        else:
            row._dot.set_from_icon_name(
                "mail-unread-symbolic" if unread else "mail-read-symbolic"
            )
            if unread:
                row._dot.remove_css_class("dim-label")
            else:
                row._dot.add_css_class("dim-label")
            row._sender_lbl.set_label(sender)
            row._sender_lbl.set_css_classes(
                ["heading" if unread else "body"])
            row._time_lbl.set_label(short_time(msg.get("received", "")))
            row._subj_lbl.set_label(subject)
            row._subj_lbl.set_css_classes(
                ["heading"] if unread else [])
            if preview:
                if row._prev_lbl is None:
                    prev_lbl = Gtk.Label(label=preview, xalign=0, ellipsize=Pango.EllipsizeMode.END)
                    prev_lbl.add_css_class("dim-label")
                    prev_lbl.add_css_class("caption")
                    body = row._sender_lbl.get_parent().get_parent()
                    body.append(prev_lbl)
                    row._prev_lbl = prev_lbl
                else:
                    row._prev_lbl.set_label(preview)
                    row._prev_lbl.set_visible(True)
            elif row._prev_lbl is not None:
                row._prev_lbl.set_visible(False)
            # Rebuild flags box.
            child = row._flags.get_first_child()
            while child is not None:
                nxt = child.get_next_sibling()
                row._flags.remove(child)
                child = nxt

        icons = []
        if msg.get("important"):
            icons.append(("mail-mark-important-symbolic", _("High importance")))
        if msg.get("starred"):
            icons.append(("starred-symbolic", _("Flagged")))
        if msg.get("meeting"):
            # Meeting invite/update/cancellation — mirrors Outlook's
            # calendar glyph so invites stand out in the list.
            icons.append(("x-office-calendar-symbolic", _("Meeting")))
        if msg.get("has_attachments"):
            icons.append(("mail-attachment-symbolic", _("Has attachments")))
        for icon, tip in icons:
            img = Gtk.Image.new_from_icon_name(icon)
            img.set_tooltip_text(tip)
            row._flags.append(img)
        cats = msg.get("categories") or []
        if cats:
            # Outlook categories: a coloured dot per category (tooltip = names).
            dot = Gtk.Label(label="●" * min(len(cats), 3))
            dot.add_css_class("cloudy-mail-category-dot")
            dot.set_tooltip_text(", ".join(cats))
            row._flags.append(dot)
        row._flags.set_visible(bool(icons or cats))
        self._apply_thread_item(row, item)

    def _apply_thread_item(self, row, item: dict | None) -> None:
        """Head/child decoration for the threaded list (no-op flat)."""
        kind = (item or {}).get("kind", "single")
        head = kind == "head"
        row._thread_cid = (item or {}).get("thread", "") if head else ""
        # A collapsed conversation acts as all of its messages (Outlook):
        # Delete / Archive / Mark read on the head apply to the whole thread.
        row._thread_mids = (list(item["mids"]) if head and not item["expanded"]
                            else None)
        if head:
            row._unread = bool(item.get("unread"))
        # In the threaded list every top-level row reserves the expander's
        # slot (singles get an invisible one) so the columns line up.
        row._expander.set_visible(item is not None and kind != "child")
        row._expander.set_opacity(1.0 if head else 0.0)
        row._expander.set_sensitive(head)
        if head:
            row._expander.set_icon_name("pan-down-symbolic" if item["expanded"]
                                        else "pan-end-symbolic")
            row._expander.set_tooltip_text(_("Hide the conversation")
                                           if item["expanded"]
                                           else _("Show the conversation"))
        row._count_lbl.set_visible(head)
        if head:
            row._count_lbl.set_label(str(item["count"]))
            row._count_lbl.set_tooltip_text(
                ngettext("%d message", "%d messages", item["count"]) % item["count"])
        row._hbox.set_margin_start(60 if kind == "child" else 12)
        if kind == "child":
            row.add_css_class("cloudy-thread-child")
        else:
            row.remove_css_class("cloudy-thread-child")

    # -- open a message into the reading pane -----------------------------
    def _on_list_scrolled(self, adj) -> None:
        if (self._next_token and not self._loading_more
                and adj.get_value() >= adj.get_upper() - adj.get_page_size() - 300):
            self._load_more()
        # Offer a jump back to the newest (top) once scrolled down a screenful.
        self._to_top_btn.set_visible(adj.get_value() > adj.get_page_size())

    def _on_go_latest(self, _btn) -> None:
        self._list_scroll.get_vadjustment().set_value(0)
        self._to_top_btn.set_visible(False)

    def _on_list_pressed(self, gesture, _n_press, _x, _y) -> None:
        mods = gesture.get_current_event_state()
        if mods & (Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.CONTROL_MASK):
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return  # let Shift/Ctrl extend the selection
        # Bare click: drop the current selection (the listbox then selects the
        # clicked row, or nothing when the click lands on empty space). DENIED
        # so this gesture doesn't consume the press — the listbox still selects.
        self._list.unselect_all()
        gesture.set_state(Gtk.EventSequenceState.DENIED)

    def _on_row_activated(self, _list, row) -> None:
        if getattr(row, "_more", False):
            self._load_more()
            return
        mid = getattr(row, "_mid", None)
        if mid is not None:
            self.open_message(mid)  # guarded; a re-click just reveals the reader

    def _on_list_double(self, _gesture, n_press, _x, y) -> None:
        if n_press != 2:
            return
        row = self._list.get_row_at_y(int(y))
        if row is None or getattr(row, "_more", False):
            return
        mid = getattr(row, "_mid", None)
        if mid is not None:
            self.open_message_window(mid)

    def open_message_window(self, mid) -> None:
        """Pop a message out into its own read-only top-level window."""
        from .message_window import MessageWindow

        MessageWindow(self._window, self._account, mid).present()

    def _on_selection_changed(self, _list) -> None:
        # Open in the reader when exactly one message is selected; a multi-row
        # selection (Shift/Ctrl) keeps the current reader for batch actions.
        rows = [r for r in self._list.get_selected_rows()
                if getattr(r, "_mid", None) is not None]
        if len(rows) == 1 and rows[0]._mid != self._open_mid:
            self.open_message(rows[0]._mid)
        self._delete_btn.set_sensitive(bool(rows) or bool(self._open_mid))

    def _selected_mids(self) -> list:
        """Action targets of the selection — a collapsed conversation head
        stands for every loaded message in it."""
        out = []
        for r in self._list.get_selected_rows():
            if getattr(r, "_mid", None) is None:
                continue
            for mid in getattr(r, "_thread_mids", None) or [r._mid]:
                if mid not in out:
                    out.append(mid)
        return out

    def _message_rows(self) -> list:
        # Only rows the filter shows: ListBox.select_row() happily selects a
        # filtered-out row, so Ctrl+A → Delete in "Unread" (a filter over the
        # Inbox) trashed every loaded Inbox message, read ones included.
        return [r for r in data_rows(self._list, "_mid") if r.get_child_visible()]

    def _nav(self, delta: int, *, extend: bool = False) -> None:
        move_selection(self._list, self._message_rows(), delta, extend=extend)

    def refresh_live(self) -> None:
        """Re-fetch the current folder from the server. Called by the notifier
        when its poll spots new mail, so the open list updates on its own instead
        of only on a manual refresh or page switch. No-op while paginating (a
        full reload would drop the "Load older" cursor mid-fetch)."""
        if self._loading_more:
            return
        if self._sorted():
            # A re-sorted listing isn't newest-first, so merging a fresh page
            # 1 into it would scramble the order and reset the cursor; it
            # refreshes on Refresh / a folder switch instead.
            self._refresh_folder_labels()
            return
        self._load_async()
        self._refresh_folder_labels()

    def _refresh_folder_labels(self) -> None:
        """Best-effort refresh of the folder dropdown's labels (unread counts)
        after a poll-triggered reload — they used to stay frozen until the view
        was rebuilt. Personal mailbox only; failures keep the current labels,
        and the current folder selection is restored by id."""
        if self._source != "me":
            return

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            return client.list_folders()

        def done(folders, error) -> bool:
            # Stale (source switched away) or failed → keep what's on screen.
            if error or not folders or self._source != "me":
                return False
            self._me_folders = folders
            self._populate_folders(folders, initial=True)  # keeps the selection
            return False

        run_async(work, done)

    def _in_drafts_folder(self) -> bool:
        """True when the active folder is Drafts (Graph well-known alias, or
        Gmail's DRAFT label)."""
        if str(self._folder_id).upper() == "DRAFT":
            return True
        current = next((f for f in self._folder_items
                        if f.get("id") == self._folder_id), None)
        return (current or {}).get("well_known") == "drafts"

    def _open_draft(self, mid) -> None:
        """Open a draft back into the composer with its formatting, inline
        images and attachments, and send it AS that draft (so a reply draft
        stays on its thread and nothing on it is lost)."""
        self._window.add_toast(_("Opening draft…"))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            msg = client.get_message(mid)
            # The composer must hold every attachment: a save syncs the
            # draft to what the composer holds, so a file it couldn't load
            # would be dropped from the draft — fail the open instead.
            files = []
            for att in msg.get("attachments") or []:
                files.append({"name": att.get("name") or _("attachment"),
                              "content_type": att.get("content_type")
                              or "application/octet-stream",
                              "data": client.fetch_mail_attachment(mid, att["id"])})
            return msg, files

        def done(res, error):
            if error:
                self._window.add_toast(
                    _("Couldn't open draft: %s") % friendly_error(error))
                return False
            msg, files = res
            from .compose_view import ComposeWindow

            def send(to, subject, body, *, cc=None, bcc=None, attachments=None,
                     importance="normal", read_receipt=False, send_at=None,
                     draft_id=None):
                from .clients import build_account_client

                client = build_account_client(
                    self._window.get_application(), self._account)
                extra = {"send_at": send_at} if send_at else {}
                saved = client.save_draft(
                    to=to, subject=subject, body=body, cc=cc, bcc=bcc, html=True,
                    attachments=attachments, importance=importance,
                    draft_id=draft_id or mid, **extra) or {}
                client.send_draft(saved.get("id") or draft_id or mid)
                self._invalidate_messages()

            body = msg.get("body", "") or ""
            html_body = body if msg.get("body_html") else None
            ComposeWindow(self._window, self._account,
                          from_label=self._from_label(), send_fn=send,
                          to=msg.get("to", ""), subject=msg.get("subject", ""),
                          cc=msg.get("cc", ""), bcc=msg.get("bcc", ""),
                          body="" if html_body is not None else body,
                          body_html=html_body,
                          inline_images=msg.get("inline_images"),
                          attachments=files, draft_id=mid,
                          send_with_draft_id=True, title=_("Draft"),
                          draft_fn=self._make_draft_fn(),
                          can_schedule=self._can_schedule()).present()
            return False

        run_async(work, done)

    def open_message(self, mid) -> None:
        """Open a message in the reading pane (also used to deep-link from the
        dashboard). Selects its list row when that row is present. A message in
        Drafts opens back into the composer instead."""
        if self._in_drafts_folder():
            self._open_draft(mid)
            return
        if mid == self._open_mid:
            self._split.set_show_content(True)  # already open; just reveal it
            return
        self._open_mid = mid
        # Drop the previous message's body NOW: reply shortcuts (Ctrl+R) fire
        # before the fetch completes, and a stale _open_msg would quietly build
        # the reply from the previously-open message.
        self._open_msg = None
        # Group conversations are read-only (no per-user delete).
        self._delete_btn.set_sensitive(not str(mid).startswith("group:"))
        self._reply_btn.set_sensitive(False)  # enabled once the body loads
        self._reply_all_btn.set_sensitive(False)
        self._forward_btn.set_sensitive(False)
        self._archive_btn.set_sensitive(False)
        self._more_btn.set_sensitive(False)
        # The Unread view keeps the open message listed even once read;
        # re-filter so the PREVIOUSLY open (now read) one drops out.
        if self._list_filter() == "unread":
            self._list.invalidate_filter()
        self._reader.set_child(self._reader_loading())
        self._split.set_show_content(True)  # reveal the reader when collapsed

        row = self._rows_by_id.get(mid)
        if row is not None and row not in self._list.get_selected_rows():
            self._list.unselect_all()
            self._list.select_row(row)

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            msg = client.get_message(mid)
            # Graph invites (eventMessage) arrive pre-parsed on the message;
            # otherwise look for an iMIP .ics attachment (Gmail, external).
            invite = msg.get("invite") or self._parse_invite(client, mid, msg)
            if invite is not None:
                msg["invite"] = invite
            from .message_view import prepare_message

            return prepare_message(msg)  # heavy image work stays off-thread

        run_async(work, lambda full, error: self._show_message(mid, full, error))

    def _parse_invite(self, client, mid, msg) -> dict | None:
        """If the message carries a ``text/calendar`` invite (REQUEST or CANCEL),
        fetch + parse it so the reader can show the event and offer Accept/Decline.
        Runs on the worker thread (network). Returns the invite dict with
        ``my_response`` filled in, or ``None``."""
        from ..core import ics

        for att in msg.get("attachments") or []:
            ct = (att.get("content_type") or "").lower()
            name = (att.get("name") or "").lower()
            if not (ct.startswith("text/calendar") or name.endswith(".ics")):
                continue
            try:
                raw = client.fetch_mail_attachment(mid, att["id"])
                invite = ics.parse_invite(raw.decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001 - a bad/partial .ics just means no bar
                invite = None
            if not invite or invite.get("method") not in ("REQUEST", "CANCEL"):
                continue
            mine = ics.find_attendee(invite, self._account.display_name)
            invite["my_response"] = (mine or {}).get("partstat", "")
            return invite
        return None

    def _show_message(self, mid, msg, error) -> bool:
        if mid != self._open_mid:
            return False  # user already opened another message
        if error:
            self._reader.set_child(self._reader_placeholder(
                "dialog-error-symbolic", _("Couldn't open message"), error,
            ))
            return False
        from .message_view import build_message_content

        is_group = str(mid).startswith("group:")
        conv_box = None
        if msg.get("conversation_id") and not is_group:
            conv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._reader.set_child(build_message_content(
            msg, on_open_attachment=self._open_attachment,
            on_rsvp=self._on_invite_rsvp if msg.get("invite") else None,
            on_save_attachment=self._save_attachment,
            on_save_all=self._save_all_attachments,
            conversation=conv_box,
            on_unsubscribe=None if is_group else self._on_unsubscribe))
        self._open_msg = msg
        self._reply_btn.set_sensitive(True)
        # Reply-all and Forward only make sense for a real mailbox message, not a
        # read-only group-conversation thread (group: ids).
        self._reply_all_btn.set_sensitive(not is_group)
        self._forward_btn.set_sensitive(not is_group)
        self._archive_btn.set_sensitive(not is_group and self._can_archive())
        self._more_btn.set_sensitive(True)
        self._mark_read(mid)
        if conv_box is not None:
            self._load_conversation(mid, msg["conversation_id"], conv_box)
        return False

    # -- conversation (thread) strip ------------------------------------------
    def _load_conversation(self, mid, conv_id, box) -> None:
        """Fill the reader's thread strip with the other messages of this
        conversation (from every folder — Sent replies included), oldest
        first. Cached per conversation; a single-message thread shows nothing."""
        cached = self._conv_cache.get(conv_id)
        if cached is not None:
            self._fill_conversation(mid, box, cached)

        def work():
            client = self._client()
            if not hasattr(client, "get_conversation"):
                return []
            return client.get_conversation(mid, conv_id)

        def done(rows, error) -> bool:
            if error or rows is None or mid != self._open_mid:
                return False
            self._conv_cache[conv_id] = rows
            if box.get_root() is not None:
                self._fill_conversation(mid, box, rows)
            return False

        run_async(work, done)

    def _fill_conversation(self, mid, box, rows) -> None:
        child = box.get_first_child()
        while child is not None:
            box.remove(child)
            child = box.get_first_child()
        if len(rows) < 2:
            return
        expander = Gtk.Expander(
            label=ngettext("Conversation · %d message", "Conversation · %d messages",
                           len(rows)) % len(rows),
            margin_top=6, margin_bottom=6, margin_start=20, margin_end=20)
        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        listbox.add_css_class("boxed-list")
        listbox.add_css_class("cloudy-mail-thread")
        for row_msg in rows:
            row = Gtk.ListBoxRow(activatable=row_msg.get("id") != mid)
            row._mid = row_msg.get("id")
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                           margin_top=6, margin_bottom=6, margin_start=10,
                           margin_end=10)
            who = Gtk.Label(label=_oneline(sender_name(row_msg.get("from", "")))
                            or _("Unknown sender"), xalign=0,
                            ellipsize=Pango.EllipsizeMode.END, width_chars=14,
                            max_width_chars=18)
            who.add_css_class("heading" if row_msg.get("id") == mid else "body")
            line.append(who)
            prev = Gtk.Label(label=_oneline(row_msg.get("preview", "")), xalign=0,
                             hexpand=True, ellipsize=Pango.EllipsizeMode.END)
            prev.add_css_class("dim-label")
            line.append(prev)
            when = Gtk.Label(label=short_time(row_msg.get("received", "")))
            when.add_css_class("dim-label")
            when.add_css_class("caption")
            line.append(when)
            row.set_child(line)
            listbox.append(row)
        listbox.connect("row-activated",
                        lambda _l, r: self.open_message(r._mid) if r._mid else None)
        expander.set_child(listbox)
        box.append(expander)

    def _on_invite_rsvp(self, action: str) -> None:
        """Answer the open message's meeting invite: email a METHOD:REPLY
        VCALENDAR back to the organizer (iMIP), then mirror the answer onto the
        user's own calendar so an accepted invite actually shows up there.
        ``action`` is accept | tentativelyAccept | decline — or
        ``removeCancelled`` for the cancellation card's remove button."""
        invite = (self._open_msg or {}).get("invite")
        if not invite:
            return
        if action == "removeCancelled":
            self._remove_cancelled(invite)
            return
        # A provider-staged event (Graph eventMessage) answers through the real
        # RSVP action with sendResponse=true — Exchange then notifies the
        # organizer and updates their attendee tracking itself. A hand-built
        # iMIP reply attachment is NOT auto-processed by Exchange organizers,
        # so it's kept only as the fallback for plain .ics invites below.
        staged_id = invite.get("event_id")
        if staged_id:
            self._window.add_toast(_("Sending response…"))

            def graph_work():
                from .clients import build_account_client

                client = build_account_client(
                    self._window.get_application(), self._account)
                client.respond_event(staged_id, action, send=True)
                invalidate_cached(self._window.get_application(),
                                  self._account.id, "events")
                return action, True

            run_async(graph_work, lambda res, err, m=self._open_mid:
                      self._on_invite_replied(m, res, err))
            return
        if not invite.get("organizer_email"):
            self._window.add_toast(_("This invite has no organizer to reply to."))
            return
        self._window.add_toast(_("Sending response…"))
        me = self._account.display_name

        def work():
            from ..core import ics
            from .clients import build_account_client

            mine = ics.find_attendee(invite, me)
            reply = ics.build_reply(invite, attendee_email=me,
                                    attendee_cn=(mine or {}).get("cn", ""),
                                    action=action)
            prefix = ics.RSVP_PARTSTAT[action][1]
            subject = "%s: %s" % (prefix, invite.get("summary") or _("Meeting"))
            client = build_account_client(self._window.get_application(), self._account)
            client.send_mail(
                to=[invite["organizer_email"]], subject=subject,
                body=_("%s the invitation.") % prefix,
                attachments=[{"name": "invite.ics",
                              "content_type": "text/calendar; method=REPLY; charset=UTF-8",
                              "data": reply.encode("utf-8")}])
            return action, self._sync_invite_to_calendar(client, invite, action)

        run_async(work, lambda res, err, m=self._open_mid:
                  self._on_invite_replied(m, res, err))

    def _sync_invite_to_calendar(self, client, invite, action) -> bool:
        """Mirror a mail RSVP onto the user's own calendar (worker thread).
        Exchange/Google usually auto-stage an emailed invite as a tentative
        event — find that copy by its iMIP UID and set the response there
        *without* re-notifying the organizer (the iMIP reply just did). When the
        provider didn't stage it (an external invite), create the event locally
        on accept/tentative. Best-effort: the reply already went out."""
        from ..core import ics

        try:
            eid = client.find_event_by_uid(invite.get("uid", ""))
            if eid:
                client.respond_event(eid, action, send=False)
            elif action == "decline":
                return True  # nothing staged, nothing to remove
            else:
                start = ics.ical_to_iso(invite.get("dtstart", ""))
                end = ics.ical_to_iso(invite.get("dtend", "")) or start
                if not start:
                    return False
                client.create_event(
                    subject=invite.get("summary") or _("Meeting"),
                    start_iso=start, end_iso=end,
                    location=invite.get("location", ""),
                    body=invite.get("description", ""),
                    all_day=bool(invite.get("all_day")))
            invalidate_cached(self._window.get_application(),
                              self._account.id, "events")
            return True
        except Exception:  # noqa: BLE001 - calendar mirror is best-effort
            return False

    def _remove_cancelled(self, invite) -> None:
        """Take a cancelled meeting off the user's calendar (looked up by its
        iMIP UID)."""
        self._window.add_toast(_("Removing from calendar…"))

        def work():
            from .clients import build_account_client

            client = build_account_client(self._window.get_application(), self._account)
            eid = (invite.get("event_id")
                   or client.find_event_by_uid(invite.get("uid", "")))
            if not eid:
                return False
            client.delete_event(eid)
            invalidate_cached(self._window.get_application(),
                              self._account.id, "events")
            return True

        def done(removed, error):
            if error:
                self._window.add_toast(
                    _("Couldn't remove it: %s") % friendly_error(error))
            elif removed:
                self._window.add_toast(_("Removed from calendar."))
                # The invite is resolved — refresh the Calendar tab's badge.
                notifier = getattr(
                    self._window.get_application(), "notifier", None)
                if notifier is not None and hasattr(notifier, "refresh_invites"):
                    notifier.refresh_invites(self._account.id)
            else:
                self._window.add_toast(_("That meeting isn't on your calendar."))
            return False

        run_async(work, done)

    def _on_invite_replied(self, mid, result, error) -> bool:
        if error:
            self._window.add_toast(_("Couldn't send response: %s") % friendly_error(error))
            return False
        action, synced = result
        # Reflect the new answer in the open reader without a full reload.
        self._window.add_toast(_("Response sent — calendar updated.") if synced
                               else _("Response sent."))
        # The Calendar tab's pending-invite badge only re-checks on its slow
        # poll — nudge it now so it doesn't advertise an answered invite for
        # the next ten minutes.
        notifier = getattr(self._window.get_application(), "notifier", None)
        if notifier is not None and hasattr(notifier, "refresh_invites"):
            notifier.refresh_invites(self._account.id)
        # Only patch the reader if it still shows the invite that was answered
        # — the user may have opened another invite while the reply was in
        # flight, which must not be marked Accepted/Declined.
        if (mid == self._open_mid and self._open_msg
                and self._open_msg.get("invite")):
            partstat = {"accept": "ACCEPTED", "tentativelyAccept": "TENTATIVE",
                        "decline": "DECLINED"}.get(action, "")
            self._open_msg["invite"]["my_response"] = partstat
            self._show_message(self._open_mid, self._open_msg, None)
        return False

    # -- attachments ------------------------------------------------------
    def _open_attachment(self, att) -> None:
        from .attachments import open_attachment

        open_attachment(self._window, self._account, self._open_mid, att,
                        self._window.add_toast)

    def _save_attachment(self, att) -> None:
        from .attachments import save_attachment

        save_attachment(self._window, self._account, self._open_mid, att,
                        self._window.add_toast)

    def _save_all_attachments(self, atts) -> None:
        from .attachments import save_all_attachments

        save_all_attachments(self._window, self._account, self._open_mid, atts,
                             self._window.add_toast)

    def _save_as_eml(self, mid) -> None:
        """Download the whole message as RFC 822 and offer to save it."""
        msg = self._open_msg or {}
        name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ",
                      msg.get("subject") or "message").strip()[:80] or "message"

        def work():
            return self._client().fetch_message_mime(mid)

        def done(data, error) -> bool:
            if error or not data:
                self._window.add_toast(_("Couldn't export: %s")
                                       % friendly_error(error or _("no data")))
                return False
            from .attachments import save_bytes_dialog

            save_bytes_dialog(
                self._window, data, f"{name}.eml",
                lambda err: self._window.add_toast(
                    _("Couldn't save: %s") % friendly_error(err) if err
                    else _("Saved")),
                on_cancel=lambda: None)
            return False

        run_async(work, done)

    # -- compose / reply --------------------------------------------------
    def _send_context(self):
        """Return ``(source, address)`` for sending as the active mailbox.

        Shared mailboxes have their own address (send-as); Me and Teams/group
        sources fall back to the signed-in user for new messages."""
        if self._source == "shared" and self._ctx_current is not None:
            return "shared", self._ctx_current["id"]
        return "me", None

    def _from_label(self) -> str:
        source, address = self._send_context()
        if source == "shared" and address:
            return address
        return self._account.display_name

    def _can_schedule(self) -> bool:
        """Scheduled (deferred) send: Exchange honours it; the Gmail API has
        no scheduled send."""
        return self._account.provider == "microsoft"

    def _client(self):
        from .clients import build_account_client

        return build_account_client(self._window.get_application(), self._account)

    def _make_draft_fn(self):
        """A ``draft_fn`` for the composer, saving into the provider's Drafts.
        The composer passes ``draft_id`` once a draft exists (the first save
        creates it, or a resumed draft's id), so saves update that draft in
        place instead of duplicating it. Returns the provider's ``{"id"}``."""
        source, address = self._send_context()

        def save_draft(to, subject, body, *, cc=None, bcc=None, attachments=None,
                       draft_id=None):
            result = self._client().save_draft(
                to=to, subject=subject, body=body, source=source,
                address=address, cc=cc, bcc=bcc, html=True,
                attachments=attachments, draft_id=draft_id)
            self._invalidate_messages()
            return result if isinstance(result, dict) else {}

        return save_draft

    def _delete_draft_fn(self):
        def delete(draft_id):
            client = self._client()
            if hasattr(client, "delete_draft"):
                client.delete_draft(draft_id)
            else:
                client.delete_message(draft_id)
            self._invalidate_messages()

        return delete

    def _compose(self, **kwargs) -> None:
        """Open a ComposeWindow with the view's standard draft plumbing."""
        from .compose_view import ComposeWindow

        kwargs.setdefault("from_label", self._from_label())
        if kwargs.get("body_html") is None:
            kwargs.pop("body_html", None)
        kwargs.setdefault("draft_fn", self._make_draft_fn())
        kwargs.setdefault("delete_draft_fn", self._delete_draft_fn())
        kwargs.setdefault("can_schedule", self._can_schedule())
        ComposeWindow(self._window, self._account, **kwargs).present()

    def _on_compose_clicked(self, _btn) -> None:
        source, address = self._send_context()

        def send(to, subject, body, *, cc=None, bcc=None,
                 attachments=None, importance="normal", read_receipt=False,
                 send_at=None):
            extra = {"send_at": send_at} if send_at else {}
            self._client().send_mail(
                to=to, subject=subject, body=body, source=source,
                address=address, cc=cc, bcc=bcc, html=True,
                attachments=attachments, importance=importance,
                read_receipt=read_receipt, **extra)
            self._invalidate_messages()

        self._compose(send_fn=send, body_html=signature_html(self._account) or None)

    def _on_reply_clicked(self, _btn) -> None:
        self._open_reply(reply_all=False)

    def _on_reply_all_clicked(self, _btn) -> None:
        self._open_reply(reply_all=True)

    def _my_addresses(self) -> list:
        mine = [self._account.display_name]
        source, address = self._send_context()
        if source == "shared" and address:
            mine.append(address)
        return mine

    def _open_reply(self, *, reply_all: bool) -> None:
        mid = self._open_mid
        if not mid or self._open_msg is None:
            return  # body not loaded yet — nothing reliable to reply to
        meta = self._open_msg
        subject = meta.get("subject", "")
        if subject and not subject.lower().startswith("re:"):
            subject = _("Re: %s") % subject
        is_group = str(mid).startswith("group:")
        to, cc = reply_defaults(meta, self._my_addresses(), reply_all)

        def send(to, subject, body, *, cc=None, bcc=None,
                 attachments=None, importance="normal", read_receipt=False,
                 send_at=None):
            # The composer's To/Cc/Bcc/Subject are what the user ended up
            # with — pass them through so edits are honoured (they used to be
            # dropped: the reply went to the original recipients regardless).
            kwargs = {"reply_all": reply_all, "html": True,
                      "attachments": attachments, "read_receipt": read_receipt}
            if not is_group:
                kwargs.update(to=to, cc=cc or [], bcc=bcc or [],
                              subject=subject, importance=importance)
                if send_at:
                    kwargs["send_at"] = send_at
            self._client().reply_mail(mid, body, **kwargs)
            self._invalidate_messages()

        self._compose(
            send_fn=send, to=to or (meta.get("from", "") if is_group else ""),
            cc=cc, subject=subject,
            body_html=signature_html(self._account) or None,
            from_label=(self._from_label() if self._source == "shared"
                        else self._account.display_name),
            title=_("Reply All") if reply_all else _("Reply"),
            recipients_editable=not is_group, subject_editable=not is_group,
            can_schedule=self._can_schedule() and not is_group)

    def _on_forward_clicked(self, _btn) -> None:
        mid = self._open_mid
        if not mid or self._open_msg is None:
            return  # body not loaded yet — nothing reliable to forward
        msg = self._open_msg
        subject = msg.get("subject", "")
        if subject and not subject.lower().startswith(("fwd:", "fw:")):
            subject = _("Fwd: %s") % subject
        # Both providers forward server-side: Graph's createForward/forward
        # and the Gmail client's own forward rebuild the message with the
        # original HTML body, inline images and attachments underneath the
        # new text — so the composer holds only the new text + signature.

        def send(to, subject, body, *, cc=None, bcc=None,
                 attachments=None, importance="normal", read_receipt=False,
                 send_at=None):
            extra = {"send_at": send_at} if send_at else {}
            self._client().forward_mail(
                mid, to, body, html=True, cc=cc, bcc=bcc, subject=subject,
                attachments=attachments, importance=importance,
                read_receipt=read_receipt, **extra)
            self._invalidate_messages()

        self._compose(send_fn=send, subject=subject,
                      body_html=signature_html(self._account) or None,
                      title=_("Forward"))

    def _invalidate_messages(self) -> None:
        """Drop this account's cached mail lists + the Dashboard aggregate after
        a send/reply/forward, so the Sent folder (and unread counts) revalidate
        instead of serving the pre-send cache as fresh. Thread-safe — the send
        wrappers call this from their worker thread."""
        invalidate_cached(self._window.get_application(),
                          self._account.id, "messages")

    # -- write-back: read state / flag / move / delete ---------------------
    def _sync_cached_row(self, mid) -> None:
        """After mutating a message dict in place, refresh its row, re-persist
        the folder cache (same dict identity) and drop the Dashboard aggregate
        (its unread counts changed)."""
        cached = self._messages_by_id.get(mid)
        if cached is not None:
            self._refresh_row(mid, cached)
        cache = self._window.get_application().cache
        entry = cache.get(self._cache_key())
        if entry is not None:
            cache.set(self._cache_key(), entry[0])
        cache.invalidate(prefix="dashboard:")

    def _mark_read(self, mid) -> None:
        cached = self._messages_by_id.get(mid)
        if cached is not None and cached.get("is_read", True):
            return  # already read; no write needed
        self._set_read(mid, True)

    def _set_read(self, mid, read: bool) -> None:
        self._set_read_many([mid], read)

    def _set_read_many(self, mids, read: bool) -> None:
        mids = [m for m in mids if m and not str(m).startswith("group:")]
        if not mids:
            return
        notifier = getattr(self._window.get_application(), "notifier", None)
        for mid in mids:
            cached = self._messages_by_id.get(mid)
            if cached is None:
                continue
            cached["is_read"] = read  # also updates the cached list (same dict)
            self._sync_cached_row(mid)
            # Reflect the read in the sidebar/tab unread badge right away. The
            # badge counts the personal inbox only, so don't decrement it for a
            # shared mailbox / non-inbox folder (the next poll re-syncs anyway).
            if (read and self._source == "me"
                    and self._folder_id in (self._inbox_id, "unread")
                    and notifier is not None
                    and hasattr(notifier, "mark_mail_read")):
                notifier.mark_mail_read(self._account.id, mid)

        def work():
            client = self._client()
            for mid in mids:
                client.mark_read(mid, read)

        # Best-effort (e.g. Gmail not re-consented): ignore the outcome.
        run_async(work, lambda _r, _e: False)

    def _set_flag(self, mid, flagged: bool) -> None:
        self._set_flag_many([mid], flagged)

    def _set_flag_many(self, mids, flagged: bool) -> None:
        """Flag/star messages for follow-up (optimistic row update)."""
        mids = [m for m in mids if m and not str(m).startswith("group:")]
        for mid in mids:
            cached = self._messages_by_id.get(mid)
            if cached is not None:
                cached["starred"] = flagged
                self._sync_cached_row(mid)
        if self._open_msg is not None and self._open_mid in mids:
            self._open_msg["starred"] = flagged

        def work():
            client = self._client()
            failed = []
            for mid in mids:
                try:
                    client.set_flag(mid, flagged)
                except Exception as exc:  # noqa: BLE001 - per-message rollback
                    failed.append((mid, str(exc)))
            return failed

        run_async(work, lambda failed, error: self._flag_failed(
            failed or [(m, error) for m in mids] if (failed or error) else [],
            flagged))

    def _flag_failed(self, failures, flagged: bool) -> bool:
        if not failures:
            return False
        for mid, _err in failures:
            cached = self._messages_by_id.get(mid)
            if cached is not None:  # roll the optimistic flip back
                cached["starred"] = not flagged
                self._sync_cached_row(mid)
        self._window.add_toast(_("Couldn't update the flag: %s")
                               % friendly_error(failures[0][1]))
        return False

    # -- folder context -------------------------------------------------------
    def _folder_item(self, fid=None) -> dict:
        fid = self._fetch_folder() if fid is None else fid
        return next((f for f in self._folder_items if f.get("id") == fid), {})

    def _current_wk(self) -> str:
        """Well-known role of the folder the list shows ("inbox", "drafts",
        "deleteditems", "junkemail", "archive", "sentitems" — or "")."""
        if self._folder_id == "unread":
            return "inbox"
        return (self._folder_item().get("well_known") or "")

    def _can_archive(self) -> bool:
        wk = self._current_wk()
        if self._account.provider == "google":
            # Gmail's Archive = "remove from Inbox": only meaningful there.
            return wk == "inbox"
        return wk not in ("archive", "deleteditems", "drafts", "outbox") and \
            not str(self._folder_id).startswith("group:")

    # -- actions for one or many messages -----------------------------------
    def _message_actions(self, mids) -> list:
        """``[(label, callback)]`` for the context menu / overflow menu."""
        mids = [m for m in mids if m and not str(m).startswith("group:")]
        if not mids:
            return []
        msgs = [self._messages_by_id.get(m)
                or (self._open_msg if m == self._open_mid else None) or {}
                for m in mids]
        acts = []
        any_unread = any(not m.get("is_read", True) for m in msgs)
        acts.append((_("Mark as Read") if any_unread else _("Mark as Unread"),
                     lambda: self._set_read_many(mids, any_unread)))
        all_flagged = all(m.get("starred") for m in msgs)
        acts.append((_("Remove Flag") if all_flagged else _("Flag for Follow-up"),
                     lambda: self._set_flag_many(mids, not all_flagged)))
        if self._can_archive():
            acts.append((_("Archive"), lambda: self._archive(mids)))
        acts.append((_("Move to Folder…"), lambda: self._move_dialog(mids)))
        wk = self._current_wk()
        if wk == "junkemail":
            acts.append((_("Not Junk"), lambda: self._junk(mids, False)))
        elif wk not in ("drafts", "sentitems", "outbox", "deleteditems"):
            acts.append((_("Mark as Junk"), lambda: self._junk(mids, True)))
        if wk == "deleteditems":
            acts.append((_("Restore to Inbox"), lambda: self._restore(mids)))
        if self._account.provider == "microsoft":
            acts.append((_("Categorize…"), lambda: self._categories_dialog(mids)))
        elif any(str(f.get("id", "")).startswith("Label_")
                 for f in self._me_folders):
            acts.append((_("Labels…"), lambda: self._labels_dialog(mids)))
        if len(mids) == 1:
            acts.extend(self._single_message_actions(mids[0], msgs[0], wk))
        if wk == "deleteditems" and self._account.provider == "microsoft":
            acts.append((_("Delete Permanently…"), lambda: self._delete(mids)))
        elif wk != "deleteditems":
            acts.append((_("Move to Trash"), lambda: self._delete(mids)))
        return acts

    def _sender_address(self, mid, msg) -> str:
        """The sender's address when known (Graph list rows carry only the
        name — the open message has both)."""
        if mid == self._open_mid and self._open_msg is not None:
            msg = self._open_msg
        addr = sender_email((msg or {}).get("from", "") or "")
        return addr if "@" in addr else ""

    def _single_message_actions(self, mid, msg, wk) -> list:
        acts = []
        ms = self._account.provider == "microsoft"
        if ms and self._source == "me" and wk in ("inbox", ""):
            focused = (msg or {}).get("focused") or (
                (self._open_msg or {}).get("focused")
                if mid == self._open_mid else "")
            if focused == "focused":
                acts.append((_("Move to Other"),
                             lambda: self._move_focused(mid, False)))
            elif focused == "other":
                acts.append((_("Move to Focused"),
                             lambda: self._move_focused(mid, True)))
        addr = self._sender_address(mid, msg)
        mine = {a.lower() for a in self._my_addresses() if a}
        if addr and addr.lower() not in mine and self._source == "me" \
                and wk not in ("sentitems", "drafts", "outbox"):
            acts.append((_("Block Sender…"), lambda: self._block_sender(mid, addr)))
        return acts

    def _move_focused(self, mid, focused: bool) -> None:
        """Outlook's "Move to Focused/Other": reclassify this message and
        always do so for its sender (an inferenceClassification override)."""
        msg = self._messages_by_id.get(mid) or {}
        addr = self._sender_address(mid, msg)
        if self._list_filter() in ("focused", "other"):
            self._remove_rows([mid], self._cache_key())
        elif msg:
            msg["focused"] = "focused" if focused else "other"

        def done(_r, error) -> bool:
            if error:
                self._window.add_toast(_("Couldn't move it: %s")
                                       % friendly_error(error))
                self._load_async()
                return False
            self._invalidate_messages()
            self._window.add_toast(
                (_("Moved to Focused — future mail from %s too") if focused
                 else _("Moved to Other — future mail from %s too")) % addr
                if addr else (_("Moved to Focused") if focused
                              else _("Moved to Other")))
            return False

        run_async(lambda: self._client().set_focused(mid, focused, sender=addr),
                  done)

    def _block_sender(self, mid, addr) -> None:
        from .mail_settings import confirm_block_sender

        def blocked():
            # Take the message itself out of the way too, like Outlook/Gmail.
            if self._account.provider == "microsoft":
                self._junk([mid], True)
            else:
                self._delete([mid])

        confirm_block_sender(self._window, self._account, addr, blocked)

    def _print_open(self) -> None:
        if self._open_msg is None:
            return
        from .message_view import print_message

        root = self.get_root()
        print_message(root if isinstance(root, Gtk.Window) else None,
                      self._reader.get_child(), self._open_msg)

    # -- unsubscribe (RFC 2369 / RFC 8058) -----------------------------------
    def _on_unsubscribe(self, info: dict) -> None:
        sender = sender_name((self._open_msg or {}).get("from", "")) or _("this sender")
        if info.get("one_click"):
            url = info["https"]
            dialog = Adw.AlertDialog(
                heading=_("Unsubscribe?"),
                body=_("Cloudy will ask %(sender)s to stop sending mail to this "
                       "address (a one-click unsubscribe request to %(host)s).")
                % {"sender": sender, "host": _host(url)})
            dialog.add_response("cancel", _("Cancel"))
            dialog.add_response("unsubscribe", _("Unsubscribe"))
            dialog.set_response_appearance("unsubscribe",
                                           Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_close_response("cancel")

            def done(_status, error) -> bool:
                if error:
                    self._window.add_toast(_("Couldn't unsubscribe: %s")
                                           % friendly_error(error))
                else:
                    self._window.add_toast(_("Unsubscribe request sent"))
                return False

            dialog.connect("response", lambda _d, r: r == "unsubscribe" and run_async(
                lambda: mailtools.one_click_unsubscribe(url), done))
            dialog.present(self._window)
            return
        if info.get("mailto"):
            from .compose_view import compose_to

            to, subject, body = mailtools.mailto_parts(info["mailto"])
            compose_to(self._window, self._account, to=to,
                       subject=subject or "unsubscribe", body=body)
            return
        url = info.get("https") or ""
        if not url:
            return
        dialog = Adw.AlertDialog(
            heading=_("Open Unsubscribe Page?"),
            body=_("%(sender)s handles unsubscribing on its website "
                   "(%(host)s). It opens in your browser.")
            % {"sender": sender, "host": _host(url)})
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("open", _("Open"))
        dialog.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, r: r == "open"
                       and self._window.open_uri(url))
        dialog.present(self._window)

    def _popover_menu(self, parent, actions) -> Gtk.Popover:
        pop = Gtk.Popover(has_arrow=False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                      margin_top=4, margin_bottom=4)
        for label, callback in actions:
            if label is None:
                box.append(Gtk.Separator(margin_top=2, margin_bottom=2))
                continue
            btn = Gtk.Button(label=label)
            btn.add_css_class("flat")
            btn.get_child().set_halign(Gtk.Align.START)
            btn.connect("clicked",
                        lambda _b, cb=callback: (pop.popdown(), cb()) and None)
            box.append(btn)
        pop.set_child(box)
        return pop

    def _on_list_context(self, _gesture, _n_press, _x, y) -> None:
        row = self._list.get_row_at_y(int(y))
        mid = getattr(row, "_mid", None)
        if mid is None or str(mid).startswith("group:"):
            return  # group threads are read-only
        # Right-clicking inside a multi-selection acts on all of it (like
        # Outlook/Gmail); elsewhere it re-targets the clicked row.
        selected = self._selected_mids()
        if mid in selected and len(selected) > 1:
            mids = selected
        else:
            self._list.unselect_all()
            self._list.select_row(row)
            mids = [mid]
        pop = self._popover_menu(row, self._message_actions(mids))
        pop.set_parent(row)
        pop.connect("closed", lambda p: GLib.idle_add(p.unparent))
        pop.popup()

    def _build_more_menu(self, button) -> None:
        mid = self._open_mid
        acts = list(self._message_actions([mid] if mid else []))
        if mid:
            if acts:
                acts.append((None, None))
            acts.append((_("Open in New Window"),
                         lambda: self.open_message_window(mid)))
            client_has_mime = not str(mid).startswith("group:")
            if client_has_mime:
                acts.append((_("Save as File (.eml)…"),
                             lambda: self._save_as_eml(mid)))
            if self._open_msg is not None:
                acts.append((_("Print…"), self._print_open))
        button.set_popover(self._popover_menu(button, acts))

    def _on_archive_clicked(self, _btn) -> None:
        mids = self._selected_mids() or ([self._open_mid] if self._open_mid else [])
        if mids and self._can_archive():
            self._archive(mids)

    # -- relocation (archive / junk / move / delete / restore) with Undo -----
    def _remove_rows(self, mids, key) -> None:
        """Optimistically drop rows + cache entries (and unread-badge counts)."""
        notifier = getattr(self._window.get_application(), "notifier", None)
        for mid in mids:
            row = self._rows_by_id.pop(mid, None)
            cached = self._messages_by_id.pop(mid, None)
            if (not self._threaded and row is not None
                    and row.get_parent() is self._list):
                self._list.remove(row)
            if (cached is not None and not cached.get("is_read", True)
                    and self._source == "me"
                    and self._folder_id in (self._inbox_id, "unread")
                    and notifier is not None
                    and hasattr(notifier, "mark_mail_read")):
                notifier.mark_mail_read(self._account.id, mid)
            self._drop_from_cache(mid, key)
        gone = set(mids)
        self._list_messages = [m for m in self._list_messages
                               if m.get("id") not in gone]
        if self._threaded:
            # Heads summarise several messages: regroup what's left.
            if self._list_messages:
                self._render(list(self._list_messages))
            else:
                self._render([])
        if self._open_mid in mids:
            self._open_mid = None
            self._open_msg = None
            for btn in (self._reply_btn, self._reply_all_btn, self._forward_btn,
                        self._archive_btn, self._more_btn, self._delete_btn):
                btn.set_sensitive(False)
            self._reader.set_child(self._reader_placeholder(
                "mail-read-symbolic", _("No message selected"),
                _("Pick an email from the list to read it here.")))

    def _relocate(self, mids, op, done_label: str, *, undo_from=None,
                  undoable: bool = True) -> None:
        """Run ``op(client, mid) -> new id`` for each message after removing
        them from the list optimistically. On success a toast offers Undo,
        which moves the (possibly re-keyed) messages back to the folder they
        came from; on failure the list reloads from the server."""
        mids = [m for m in mids if m and not str(m).startswith("group:")]
        if not mids:
            return
        src = self._fetch_folder()
        key = self._cache_key()
        self._remove_rows(mids, key)

        def work():
            client = self._client()
            return [op(client, mid) or mid for mid in mids]

        def done(new_ids, error) -> bool:
            if error:
                self._window.add_toast(_("Couldn't move: %s") % friendly_error(error))
                self._load_async()  # the optimistic removal was wrong
                return False
            self._invalidate_messages()
            if undoable and hasattr(self._window, "add_undo_toast"):
                self._window.add_undo_toast(
                    done_label, lambda: self._undo_relocate(new_ids, src, undo_from))
            else:
                self._window.add_toast(done_label)
            return False

        run_async(work, done)

    def _undo_relocate(self, new_ids, src, from_folder) -> None:
        def work():
            client = self._client()
            for mid in new_ids:
                client.move_message(mid, src, from_folder=from_folder)

        def done(_r, error) -> bool:
            if error:
                self._window.add_toast(_("Couldn't undo: %s") % friendly_error(error))
            self._invalidate_messages()
            if self._fetch_folder() == src:
                self._load_async()
            return False

        run_async(work, done)

    @staticmethod
    def _count_label(mids, one: str, many: str) -> str:
        return many % len(mids) if len(mids) > 1 else one

    def _archive(self, mids) -> None:
        self._relocate(
            mids, lambda c, m: c.archive_message(m),
            self._count_label(mids, _("Archived"), ngettext("Archived %d message", "Archived %d messages", len(mids))),
            undo_from=None)

    def _junk(self, mids, junk: bool) -> None:
        self._relocate(
            mids, lambda c, m: c.set_junk(m, junk),
            self._count_label(mids, _("Moved to Junk"), ngettext("Moved %d message to Junk", "Moved %d messages to Junk", len(mids)))
            if junk else
            self._count_label(mids, _("Moved to Inbox"), ngettext("Moved %d message to Inbox", "Moved %d messages to Inbox", len(mids))),
            undo_from="SPAM" if junk else "INBOX")

    def _restore(self, mids) -> None:
        src = self._fetch_folder()
        dest = "INBOX" if self._account.provider == "google" else "inbox"
        self._relocate(
            mids, lambda c, m: c.move_message(m, dest, from_folder=src),
            self._count_label(mids, _("Restored to Inbox"),
                              ngettext("Restored %d message to Inbox", "Restored %d messages to Inbox", len(mids))),
            undo_from=dest)

    # -- move to folder -----------------------------------------------------
    def _move_dialog(self, mids) -> None:
        folders = [f for f in self._folder_items
                   # _fetch_folder: in "Unread" the mail really lives in the Inbox
                   if f.get("id") not in ("unread", self._folder_id,
                                          self._fetch_folder())
                   # Gmail: DRAFT/SENT/STARRED/IMPORTANT aren't move targets.
                   and f.get("id") not in ("DRAFT", "SENT", "STARRED",
                                           "IMPORTANT")]
        if not folders:
            self._window.add_toast(_("There's no other folder to move to."))
            return
        dialog = Adw.AlertDialog(
            heading=_("Move to Folder"),
            body=ngettext("Choose a destination for %d message.",
                          "Choose a destination for %d messages.",
                          len(mids)) % len(mids))
        dd = Gtk.DropDown(model=Gtk.StringList.new([f["name"] for f in folders]),
                          enable_search=True)
        dialog.set_extra_child(dd)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("move", _("Move"))
        dialog.set_response_appearance("move", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("move")

        def on_response(_d, response):
            idx = dd.get_selected()
            if response == "move" and 0 <= idx < len(folders):
                self._move_messages(list(mids), folders[idx].get("id", ""))

        dialog.connect("response", on_response)
        dialog.present(self._window)

    def _move_messages(self, mids, dest) -> None:
        """Optimistically drop the rows, then move on the server (Undo moves
        them back)."""
        src = self._fetch_folder()
        self._relocate(
            mids, lambda c, m: c.move_message(m, dest, from_folder=src),
            self._count_label(mids, _("Message moved"), ngettext("Moved %d message", "Moved %d messages", len(mids))),
            undo_from=dest)

    def _on_delete_clicked(self, _btn=None) -> None:
        # Delete the whole selection (multi-select), or the open message if
        # nothing is selected. Group conversations can't be deleted — skip them.
        mids = [m for m in (self._selected_mids() or
                            ([self._open_mid] if self._open_mid else []))
                if m and not str(m).startswith("group:")]
        if mids:
            self._delete(mids)

    def _delete(self, mids) -> None:
        mids = [m for m in mids if m and not str(m).startswith("group:")]
        if not mids:
            return
        if self._current_wk() == "deleteditems":
            if self._account.provider == "google":
                self._window.add_toast(
                    _("Gmail deletes messages in Trash after 30 days."))
                return
            self._confirm_permanent_delete(mids)
            return
        self._relocate(
            mids, lambda c, m: c.delete_message(m),
            self._count_label(mids, _("Moved to Trash"), ngettext("Moved %d message to Trash", "Moved %d messages to Trash", len(mids))),
            undo_from="TRASH")

    def _confirm_permanent_delete(self, mids) -> None:
        dialog = Adw.AlertDialog(
            heading=_("Delete Permanently?"),
            body=ngettext("%d message will be removed from Deleted Items. Your "
                          "organization may still be able to recover it for a "
                          "while.",
                          "%d messages will be removed from Deleted Items. Your "
                          "organization may still be able to recover them for a "
                          "while.", len(mids)) % len(mids))
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def on_response(_d, response):
            if response == "delete":
                self._relocate(
                    mids, lambda c, m: c.delete_message(m, permanent=True),
                    self._count_label(mids, _("Deleted"), ngettext("Deleted %d message", "Deleted %d messages", len(mids))),
                    undoable=False)

        dialog.connect("response", on_response)
        dialog.present(self._window)

    def _drop_from_cache(self, mid, key=None) -> bool:
        cache = self._window.get_application().cache
        key = key or self._cache_key()
        cached = cache.get(key)
        if cached is not None:
            cache.set(key, [m for m in cached[0] if m.get("id") != mid])
        cache.invalidate(prefix="dashboard:")  # unread counts changed
        return False

    # -- categories (Outlook) / labels (Gmail) ------------------------------
    def _known_categories(self) -> list:
        """Category names seen on loaded mail — the suggestions. (The mailbox's
        master category list needs MailboxSettings.Read, not requested.)"""
        seen: dict = {}
        for m in list(self._messages_by_id.values()) + [self._open_msg or {}]:
            for c in m.get("categories") or []:
                seen.setdefault(c.lower(), c)
        return sorted(seen.values(), key=str.lower)

    def _categories_dialog(self, mids) -> None:
        msgs = [self._messages_by_id.get(m) or (self._open_msg or {}) for m in mids]
        current = []
        for m in msgs:
            for c in m.get("categories") or []:
                if c not in current:
                    current.append(c)
        dialog = Adw.AlertDialog(
            heading=_("Categorize"),
            body=_("Comma-separated category names. Leave empty to clear."))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        entry = Gtk.Entry(text=", ".join(current), activates_default=True)
        box.append(entry)
        known = [c for c in self._known_categories() if c not in current]
        if known:
            flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                               max_children_per_line=4)
            for name in known[:16]:
                chip = Gtk.Button(label=name)
                chip.add_css_class("pill")

                def add(_b, n=name):
                    parts = [p.strip() for p in entry.get_text().split(",")
                             if p.strip()]
                    if n not in parts:
                        entry.set_text(", ".join(parts + [n]))

                chip.connect("clicked", add)
                flow.append(chip)
            box.append(flow)
        dialog.set_extra_child(box)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("apply", _("Apply"))
        dialog.set_response_appearance("apply", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("apply")

        def on_response(_d, response):
            if response != "apply":
                return
            cats = []
            for part in entry.get_text().split(","):
                part = part.strip()
                if part and part not in cats:
                    cats.append(part)
            self._apply_categories(mids, cats)

        dialog.connect("response", on_response)
        dialog.present(self._window)

    def _apply_categories(self, mids, cats) -> None:
        for mid in mids:
            cached = self._messages_by_id.get(mid)
            if cached is not None:
                cached["categories"] = list(cats)
                self._sync_cached_row(mid)
        if self._open_msg is not None and self._open_mid in mids:
            self._open_msg["categories"] = list(cats)
            self._show_message(self._open_mid, self._open_msg, None)

        def work():
            client = self._client()
            for mid in mids:
                client.set_categories(mid, cats)

        def done(_r, error) -> bool:
            if error:
                self._window.add_toast(
                    _("Couldn't categorize: %s") % friendly_error(error))
                self._load_async()  # roll the optimistic change back
            return False

        run_async(work, done)

    def _labels_dialog(self, mids) -> None:
        labels = [f for f in self._me_folders
                  if str(f.get("id", "")).startswith("Label_")]
        msgs = [self._messages_by_id.get(m) or (self._open_msg or {}) for m in mids]
        dialog = Adw.AlertDialog(heading=_("Labels"),
                                 body=_("Apply or remove Gmail labels."))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        checks = []
        for lab in labels:
            on = all(lab["id"] in (m.get("label_ids") or []) for m in msgs)
            check = Gtk.CheckButton(label=lab.get("name", ""), active=on)
            checks.append((lab["id"], check, on))
            box.append(check)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    propagate_natural_height=True,
                                    max_content_height=320)
        scroll.set_child(box)
        dialog.set_extra_child(scroll)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("apply", _("Apply"))
        dialog.set_response_appearance("apply", Adw.ResponseAppearance.SUGGESTED)

        def on_response(_d, response):
            if response != "apply":
                return
            add = [lid for lid, c, was in checks if c.get_active() and not was]
            remove = [lid for lid, c, was in checks if not c.get_active() and was]
            if not (add or remove):
                return
            for m in msgs:
                ids = [x for x in (m.get("label_ids") or []) if x not in remove]
                m["label_ids"] = ids + [x for x in add if x not in ids]

            def work():
                client = self._client()
                for mid in mids:
                    client.set_labels(mid, add=add, remove=remove)

            def done(_r, error) -> bool:
                if error:
                    self._window.add_toast(
                        _("Couldn't update labels: %s") % friendly_error(error))
                else:
                    self._window.add_toast(_("Labels updated"))
                self._invalidate_messages()
                return False

            run_async(work, done)

        dialog.connect("response", on_response)
        dialog.present(self._window)

    # -- folder management --------------------------------------------------
    def _folder_editable(self, folder: dict) -> bool:
        fid = str(folder.get("id", ""))
        return bool(fid) and fid != "unread" and not fid.startswith("group:") \
            and not folder.get("well_known") and not folder.get("system")

    def _build_folder_menu(self, button) -> None:
        current = self._folder_item(self._folder_id)
        acts = [(_("New folder…"), lambda: self._folder_name_dialog("create"))]
        if current.get("id") and current.get("id") != "unread":
            leaf = (current.get("name") or "").split(" / ")[-1]
            acts.append((_("New subfolder in “%s”…") % leaf,
                         lambda: self._folder_name_dialog("create",
                                                          parent=current)))
        if self._folder_editable(current):
            acts.append((_("Rename “%s”…") % current.get("name", ""),
                         lambda: self._folder_name_dialog("rename",
                                                          folder=current)))
            acts.append((_("Delete “%s”…") % current.get("name", ""),
                         lambda: self._confirm_delete_folder(current)))
        button.set_popover(self._popover_menu(button, acts))

    def _folder_name_dialog(self, mode: str, *, parent=None, folder=None) -> None:
        heading = _("Rename folder") if mode == "rename" else (
            _("New subfolder") if parent else _("New folder"))
        dialog = Adw.AlertDialog(heading=heading)
        entry = Gtk.Entry(activates_default=True,
                          placeholder_text=_("Folder name"))
        if folder is not None:
            entry.set_text((folder.get("name") or "").split(" / ")[-1])
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("Rename") if mode == "rename" else _("Create"))
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("ok")

        def on_response(_d, response):
            name = entry.get_text().strip()
            if response != "ok" or not name:
                return

            def work():
                client = self._client()
                if mode == "rename":
                    client.rename_folder(folder["id"], name)
                    return None
                return client.create_folder(
                    name, parent["id"] if parent else None)

            def done(_r, error) -> bool:
                if error:
                    self._window.add_toast(_("Couldn't save the folder: %s")
                                           % friendly_error(error))
                    return False
                self._window.add_toast(_("Folder renamed") if mode == "rename"
                                       else _("Folder created"))
                self._refresh_folder_labels()
                return False

            run_async(work, done)

        dialog.connect("response", on_response)
        dialog.present(self._window)

    def _confirm_delete_folder(self, folder) -> None:
        provider_note = (_("Its messages keep their other labels.")
                         if self._account.provider == "google" else
                         _("It and its messages move to Deleted Items."))
        dialog = Adw.AlertDialog(
            heading=_("Delete “%s”?") % folder.get("name", ""),
            body=provider_note)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def on_response(_d, response):
            if response != "delete":
                return

            def done(_r, error) -> bool:
                if error:
                    self._window.add_toast(_("Couldn't delete the folder: %s")
                                           % friendly_error(error))
                    return False
                self._window.add_toast(_("Folder deleted"))
                if self._folder_id == folder["id"]:
                    self._select_folder(self._inbox_id)
                self._refresh_folder_labels()
                return False

            run_async(lambda: self._client().delete_folder(folder["id"]), done)

        dialog.connect("response", on_response)
        dialog.present(self._window)
