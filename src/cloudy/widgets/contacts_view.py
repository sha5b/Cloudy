# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Contacts surface: the people of an account — the organisation directory,
the people you work with, and the saved address book.

Shown in its own non-modal window (``widgets/contacts_window.py``), opened
from the account header's people button, the command palette, or the
composer's address-book button (pick mode).

Left pane = a **source** dropdown (``core.contacts.contact_sources``:
Directory / Frequent / Other contacts / My Contacts — work and Workspace
accounts open on the Directory), a group dropdown (My Contacts only), a
search field and the A–Z list (paginated: more pages load as you scroll).
Typing filters what's loaded; Enter searches the source on the server.
Right pane = the contact card — photo, e-mail addresses, phone numbers, work
details, notes — with **Email**, **Chat** (Microsoft work/school), **New
Event**, and either Edit/Delete (saved contacts) or **Save to My Contacts**
(read-only directory entries). In pick mode an **Add** button hands the
contact to the caller (the composer's recipient field).

Data: the per-source page/search methods in ``core.contacts.SOURCE_METHODS``
plus ``get_contact`` / ``create_contact`` / ``update_contact`` /
``delete_contact`` / ``list_contact_groups`` (shapes in ``core.contacts``),
cached under ``<account>:contacts:list:<group|all>`` (My Contacts),
``<account>:contacts:list:<source>`` (server sources) and
``<account>:contacts:groups`` (stale-while-revalidate); every write drops
``<account>:contacts:*`` so the composer's suggestion pool refreshes too.
"""

from __future__ import annotations

from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from ..core.contacts import (
    SOURCE_DIRECTORY,
    SOURCE_FREQUENT,
    SOURCE_METHODS,
    SOURCE_MINE,
    SOURCE_OTHER,
    available_sources,
    contact_display_name,
    contact_search_key,
    copy_fields,
    is_read_only,
    primary_email,
    section_letter,
)
from .format import esc
from .source_nav import (
    clear_listbox,
    ellipsize_dropdown,
    friendly_error,
    invalidate_cached,
    is_scope_error,
    message_row,
    patch_listbox,
    run_async,
    status_page,
)

CONTACTS_SCOPE_HINT = _(
    "Cloudy needs permission to use your contacts. Sign in again to grant "
    "access — everything else keeps working.")
DIRECTORY_SCOPE_HINT = _(
    "Cloudy needs permission to read your organization’s directory. Sign in "
    "again to grant access — everything else keeps working.")

_PHONE_TITLES = {"mobile": _("Mobile"), "work": _("Work"), "home": _("Home")}

#: Source dropdown labels.
SOURCE_LABELS = {
    SOURCE_DIRECTORY: _("Directory"),
    SOURCE_FREQUENT: _("Frequent"),
    SOURCE_OTHER: _("Other Contacts"),
    SOURCE_MINE: _("My Contacts"),
}


class ContactsView(Adw.Bin):
    __gtype_name__ = "CloudyContactsView"

    def __init__(self, window, account, *, standalone: bool = False,
                 toast=None, pick_fn=None):
        """``standalone``: the view fills its own window, so its headers keep
        the window controls. ``toast``: where messages go (defaults to the
        main window's overlay). ``pick_fn(contact)``: pick mode — the card
        gets an **Add** button that hands the contact to the caller."""
        super().__init__()
        self._window = window
        self._account = account
        self._toast = toast or window.add_toast
        self._pick_fn = pick_fn
        self._sources = available_sources(account.provider, account.is_personal,
                                          self._client_or_none())
        self._source = self._sources[0]
        self._group_id = ""         # "" = every contact (My Contacts only)
        self._groups: list[dict] = []
        self._contacts: list[dict] = []
        self._by_id: dict = {}
        self._next_token = None
        self._loading_more = False
        self._query = ""            # live filter over loaded contacts
        self._search_query = ""     # committed server search ("" = browse)
        self._open_id = None
        self._photos: dict = {}     # contact id -> Gdk.Texture (or None)
        self._has_data = False
        self._suppress = False

        # -- sidebar --------------------------------------------------------
        new_btn = Gtk.Button(icon_name="contact-new-symbolic",
                             tooltip_text=_("New Contact"))
        new_btn.connect("clicked", lambda *_a: self.new_contact())
        self._group_menu = Gtk.MenuButton(icon_name="view-more-symbolic",
                                          tooltip_text=_("Groups"))
        self._group_menu.set_create_popup_func(self._build_group_menu)
        header = Adw.HeaderBar(show_back_button=False)
        if not standalone:
            header.set_show_start_title_buttons(False)
            header.set_show_end_title_buttons(False)
        header.set_title_widget(Adw.WindowTitle(title=_("Contacts")))
        header.pack_start(new_btn)
        header.pack_end(self._group_menu)

        self._source_dd = Gtk.DropDown(
            model=Gtk.StringList.new([SOURCE_LABELS[s] for s in self._sources]),
            hexpand=True, tooltip_text=_("Show people from"))
        ellipsize_dropdown(self._source_dd, _("Choose where people come from"))
        self._source_dd.set_visible(len(self._sources) > 1)
        self._source_dd.connect("notify::selected", self._on_source_changed)
        self._group_dd = Gtk.DropDown(model=Gtk.StringList.new([_("All Contacts")]),
                                      hexpand=True)
        self._group_dd.add_css_class("flat")
        ellipsize_dropdown(self._group_dd, _("Choose a group"))
        self._group_dd.connect("notify::selected", self._on_group_changed)
        self._search = Gtk.SearchEntry(
            placeholder_text=_("Filter — press Enter to search all"),
            hexpand=True)
        self._search.connect("search-changed", self._on_search_changed)
        self._search.connect("activate", self._on_search_activate)
        bars = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       margin_top=6, margin_bottom=6, margin_start=10,
                       margin_end=10)
        bars.append(self._source_dd)
        bars.append(self._group_dd)
        bars.append(self._search)

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE,
                                 valign=Gtk.Align.START)
        self._list.add_css_class("navigation-sidebar")
        self._list.set_filter_func(self._filter_row)
        self._list.set_header_func(self._header_func)
        self._list.connect("row-activated", self._on_row_activated)
        self._list.connect("row-selected", self._on_row_selected)
        self._scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                          vexpand=True, child=self._list)
        self._scroll.get_vadjustment().connect("value-changed", self._on_scrolled)
        # The list, or a full-pane status (empty source / scope / error).
        self._list_stack = Gtk.Stack(vexpand=True)
        self._list_stack.add_named(self._scroll, "list")
        self._status_bin = Adw.Bin()
        self._list_stack.add_named(self._status_bin, "status")

        sidebar_tb = Adw.ToolbarView()
        sidebar_tb.add_top_bar(header)
        sidebar_tb.add_top_bar(bars)
        sidebar_tb.set_content(self._list_stack)
        sidebar_page = Adw.NavigationPage(title=_("Contacts"), tag="contacts")
        sidebar_page.set_child(sidebar_tb)

        # -- content (the card) ---------------------------------------------
        self._edit_btn = Gtk.Button(icon_name="document-edit-symbolic",
                                    tooltip_text=_("Edit Contact"), sensitive=False)
        self._edit_btn.connect("clicked", lambda *_a: self.edit_contact())
        self._delete_btn = Gtk.Button(icon_name="user-trash-symbolic",
                                      tooltip_text=_("Delete Contact"),
                                      sensitive=False)
        self._delete_btn.connect("clicked", lambda *_a: self.confirm_delete())
        content_header = Adw.HeaderBar()
        if not standalone:
            content_header.set_show_start_title_buttons(False)
            content_header.set_show_end_title_buttons(False)
        # Directory / Frequent / Other entries are read-only: instead of
        # Edit/Delete they offer a copy into the saved address book.
        self._save_btn = Gtk.Button(tooltip_text=_("Save to My Contacts"),
                                    visible=False)
        self._save_btn.set_child(Adw.ButtonContent(
            icon_name="contact-new-symbolic", label=_("Save"), can_shrink=True))
        self._save_btn.update_property([Gtk.AccessibleProperty.LABEL],
                                       [_("Save to My Contacts")])
        self._save_btn.connect("clicked", lambda *_a: self.save_to_my_contacts())
        content_header.pack_end(self._save_btn)
        content_header.pack_end(self._delete_btn)
        content_header.pack_end(self._edit_btn)
        self._card = Adw.Bin()
        self._card.set_child(status_page(
            "x-office-address-book-symbolic", _("No Contact Selected"),
            _("Pick someone from the list to see their details.")))
        content_tb = Adw.ToolbarView()
        content_tb.add_top_bar(content_header)
        content_tb.set_content(self._card)
        content_page = Adw.NavigationPage(title=_("Contact"), tag="card")
        content_page.set_child(content_tb)

        self._split = Adw.NavigationSplitView(min_sidebar_width=280,
                                              max_sidebar_width=420,
                                              sidebar_width_fraction=0.36)
        self._split.set_sidebar(sidebar_page)
        self._split.set_content(content_page)
        self.set_child(self._split)

        self._group_menu.set_visible(self._source == SOURCE_MINE)
        self._edit_btn.set_visible(self._source == SOURCE_MINE)
        self._delete_btn.set_visible(self._source == SOURCE_MINE)
        self._load_groups()
        self._show_cached_or_placeholder()
        self._load()

    # -- helpers ------------------------------------------------------------
    def _app(self):
        return self._window.get_application()

    def _client(self):
        from .clients import build_account_client

        return build_account_client(self._app(), self._account)

    def _client_or_none(self):
        """The client to probe for supported sources, or ``None`` (offer
        every source) when it can't be built without blocking."""
        app = self._app()
        getter = getattr(app, "get_account_client", None)
        try:
            client = getter(self._account) if getter is not None else None
        except Exception:  # noqa: BLE001 - probing must never break the view
            client = None
        if client is not None:
            return client
        from .clients import client_class_for

        return client_class_for(self._account)

    @property
    def source(self) -> str:
        return self._source

    def _cache_key(self) -> str:
        if self._source == SOURCE_MINE:  # the pre-sources key, kept stable
            return f"{self._account.id}:contacts:list:{self._group_id or 'all'}"
        return f"{self._account.id}:contacts:list:{self._source}"

    def _methods(self) -> tuple[str, str]:
        return SOURCE_METHODS[self._source]

    def set_source(self, source: str) -> None:
        """Switch the list to ``source`` (one of the offered sources)."""
        if source in self._sources:
            self._source_dd.set_selected(self._sources.index(source))

    def _on_source_changed(self, dd, _pspec) -> None:
        idx = dd.get_selected()
        if not 0 <= idx < len(self._sources):
            return
        source = self._sources[idx]
        if source == self._source:
            return
        self._source = source
        self._search_query = ""
        self._query = ""
        if self._search.get_text():
            self._suppress = True
            self._search.set_text("")
            self._suppress = False
        self._group_dd.set_visible(source == SOURCE_MINE and bool(self._groups))
        self._group_menu.set_visible(source == SOURCE_MINE)
        self._clear_card()
        self._show_cached_or_placeholder()
        self._load()

    def _clear_card(self) -> None:
        self._open_id = None
        for btn in (self._edit_btn, self._delete_btn):
            btn.set_sensitive(False)
            btn.set_visible(self._source == SOURCE_MINE)
        self._save_btn.set_visible(False)
        self._card.set_child(status_page(
            "x-office-address-book-symbolic", _("No Contact Selected"),
            _("Pick someone from the list to see their details.")))

    @property
    def can_chat(self) -> bool:
        return self._account.provider == "microsoft" and not self._account.is_personal

    def _set_placeholder(self, text: str) -> None:
        clear_listbox(self._list)
        self._list.append(message_row(text))
        self._list_stack.set_visible_child_name("list")

    def _set_status(self, icon: str, title: str, description: str = "",
                    button: tuple | None = None) -> None:
        """Replace the list with a full-pane status page; ``button`` is an
        optional ``(label, callback, suggested)`` call to action."""
        self._has_data = False
        clear_listbox(self._list)
        page = status_page(icon, title, description)
        page.add_css_class("compact")
        if button is not None:
            label, cb, suggested = button
            btn = Gtk.Button(label=label, halign=Gtk.Align.CENTER)
            btn.add_css_class("pill")
            if suggested:
                btn.add_css_class("suggested-action")
            btn.connect("clicked", lambda *_a: cb())
            page.set_child(btn)
        self._status_bin.set_child(page)
        self._list_stack.set_visible_child_name("status")

    def _reauth(self) -> None:
        hint = (DIRECTORY_SCOPE_HINT if self._source == SOURCE_DIRECTORY
                else CONTACTS_SCOPE_HINT)
        self._set_status("dialog-password-symbolic", _("Permission Needed"), hint,
                         (_("Sign In Again"),
                          lambda: self._window.sign_in_account(self._account), True))

    def _show_empty(self) -> None:
        """An explained empty state for the current source — never just a
        blank list. Points at the Directory when the account has one."""
        label = SOURCE_LABELS.get(self._source, "")
        if self._search_query:
            self._set_status("edit-find-symbolic", _("No Results"),
                             _("Nobody in %s matches “%s”.")
                             % (label, self._search_query))
            return
        has_dir = SOURCE_DIRECTORY in self._sources and self._source != SOURCE_DIRECTORY
        to_dir = ((_("Show Directory"), lambda: self.set_source(SOURCE_DIRECTORY),
                   False) if has_dir else None)
        if self._source == SOURCE_DIRECTORY:
            self._set_status(
                "system-users-symbolic", _("Directory Is Empty"),
                _("Your organization’s directory returned nobody. It may be "
                  "hidden from member accounts by an administrator."))
        elif self._source == SOURCE_FREQUENT:
            self._set_status(
                "system-users-symbolic", _("No Frequent Contacts Yet"),
                _("People you email, meet and chat with show up here over time.")
                + (" " + _("Everyone in your organization is in the Directory.")
                   if has_dir else ""), to_dir)
        elif self._source == SOURCE_OTHER:
            self._set_status(
                "system-users-symbolic", _("No Other Contacts Yet"),
                _("People you email but haven’t saved show up here.")
                + (" " + _("Everyone in your organization is in the Directory.")
                   if has_dir else ""), to_dir)
        elif self._group_id:
            self._set_status("system-users-symbolic", _("This Group Is Empty"))
        else:
            self._set_status(
                "x-office-address-book-symbolic", _("No Saved Contacts"),
                (_("You haven’t saved anyone yet. Everyone in your organization "
                   "is in the Directory.") if has_dir else
                 _("You haven’t saved anyone yet. Add someone with the "
                   "New Contact button.")), to_dir)

    # -- groups --------------------------------------------------------------
    def _load_groups(self) -> None:
        key = f"{self._account.id}:contacts:groups"
        cached = self._app().cache.get(key)
        if cached is not None:
            self._set_groups(cached[0])
            if cached[1]:
                return

        def done(groups, error) -> bool:
            if error or groups is None:
                return False  # the list still works without groups
            self._app().cache.set(key, groups)
            self._set_groups(groups)
            return False

        run_async(lambda: self._client().list_contact_groups(), done)

    def _set_groups(self, groups) -> None:
        self._groups = list(groups or [])
        labels = [_("All Contacts")]
        for g in self._groups:
            count = g.get("count")
            labels.append(f"{g['name']} ({count})" if count else g["name"])
        self._suppress = True
        self._group_dd.set_model(Gtk.StringList.new(labels))
        idx = next((i + 1 for i, g in enumerate(self._groups)
                    if g["id"] == self._group_id), 0)
        self._group_dd.set_selected(idx)
        self._suppress = False
        self._group_dd.set_visible(self._source == SOURCE_MINE and bool(self._groups))

    def _on_group_changed(self, dd, _pspec) -> None:
        if self._suppress:
            return
        idx = dd.get_selected()
        gid = self._groups[idx - 1]["id"] if 1 <= idx <= len(self._groups) else ""
        if gid == self._group_id:
            return
        self._group_id = gid
        self._search_query = ""
        if self._search.get_text():
            self._search.set_text("")
        self._show_cached_or_placeholder()
        self._load()

    def _build_group_menu(self, button) -> None:
        pop = Gtk.Popover(has_arrow=False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=4,
                      margin_bottom=4)
        items = [(_("New Folder…") if self._account.provider == "microsoft"
                  else _("New Group…"), self._new_group_dialog)]
        current = next((g for g in self._groups if g["id"] == self._group_id), None)
        if current is not None and not current.get("system"):
            items.append((_("Delete “%s”…") % current["name"],
                          lambda: self._confirm_delete_group(current)))
        for label, cb in items:
            btn = Gtk.Button(label=label)
            btn.add_css_class("flat")
            btn.get_child().set_halign(Gtk.Align.START)
            btn.connect("clicked", lambda _b, c=cb: (pop.popdown(), c()))
            box.append(btn)
        pop.set_child(box)
        button.set_popover(pop)

    def _new_group_dialog(self) -> None:
        dialog = Adw.AlertDialog(heading=_("New Folder") if self._account.provider
                                 == "microsoft" else _("New Group"))
        entry = Gtk.Entry(activates_default=True, placeholder_text=_("Name"))
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("Create"))
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("ok")

        def on_response(_d, response):
            name = entry.get_text().strip()
            if response != "ok" or not name:
                return
            run_async(lambda: self._client().create_contact_group(name),
                      self._on_groups_changed)

        dialog.connect("response", on_response)
        dialog.present(self)

    def _confirm_delete_group(self, group) -> None:
        dialog = Adw.AlertDialog(
            heading=_("Delete “%s”?") % group["name"],
            body=_("The contacts in it are kept.") if self._account.provider
            == "google" else _("The folder and the contacts in it are deleted."))
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def on_response(_d, response):
            if response != "delete":
                return
            if self._group_id == group["id"]:
                self._group_dd.set_selected(0)
            run_async(lambda: self._client().delete_contact_group(group["id"]),
                      self._on_groups_changed)

        dialog.connect("response", on_response)
        dialog.present(self)

    def _on_groups_changed(self, _res, error) -> bool:
        if error:
            self._toast_error(_("Couldn't update groups: %s"), error)
            return False
        invalidate_cached(self._app(), self._account.id, "contacts")
        self._load_groups()
        return False

    def _toast_error(self, template: str, error) -> None:
        if is_scope_error(error):
            self._toast(_("Sign out and in again to let Cloudy "
                          "change your contacts."))
        else:
            self._toast(template % friendly_error(error))

    # -- loading ---------------------------------------------------------------
    def _show_cached_or_placeholder(self) -> None:
        self._has_data = False
        self._next_token = None
        cached = self._app().cache.get(self._cache_key())
        if cached is not None:
            data = cached[0] or {}
            self._next_token = data.get("next")
            self._render(list(data.get("items") or []))
        else:
            self._set_placeholder(_("Loading contacts…"))

    def _load(self) -> None:
        source, group = self._source, self._group_id
        query = self._search_query
        list_name, search_name = self._methods()

        def work():
            client = self._client()
            if query:
                if source == SOURCE_MINE:
                    return client.search_contacts(query, folder_id=group), None
                return getattr(client, search_name)(query), None
            if source == SOURCE_MINE:
                return client.list_contacts_page(folder_id=group)
            return getattr(client, list_name)()

        run_async(work, lambda res, err: self._on_loaded(
            (source, group), query, res, err))

    def _on_loaded(self, where, query, result, error) -> bool:
        if where != (self._source, self._group_id) or query != self._search_query:
            return False  # the user moved on
        if error:
            if self._has_data:
                self._toast(_("Couldn't refresh contacts: %s")
                            % friendly_error(error))
            elif is_scope_error(error):
                self._reauth()
            else:
                self._set_status("dialog-error-symbolic", _("Couldn't Load Contacts"),
                                 friendly_error(error),
                                 (_("Try Again"), self.reload, False))
            return False
        items, token = result
        self._next_token = token
        if not query:
            self._app().cache.set(self._cache_key(), {"items": items, "next": token})
        self._render(items)
        return False

    def _on_scrolled(self, adj) -> None:
        if (self._next_token and not self._loading_more and not self._search_query
                and adj.get_value() >= adj.get_upper() - adj.get_page_size() - 300):
            self.load_more()

    def reload(self) -> None:
        """Drop the cached list of the current source and fetch it again."""
        self._app().cache.invalidate(prefix=self._cache_key())
        self._show_cached_or_placeholder()
        self._load()

    def load_more(self) -> None:
        token, where = self._next_token, (self._source, self._group_id)
        if not token or self._loading_more:
            return
        self._loading_more = True
        list_name = self._methods()[0]

        def work():
            client = self._client()
            if where[0] == SOURCE_MINE:
                return client.list_contacts_page(token, folder_id=where[1])
            return getattr(client, list_name)(token)

        def done(result, error) -> bool:
            self._loading_more = False
            if where != (self._source, self._group_id):
                return False
            if error:
                self._toast(_("Couldn't load more: %s") % friendly_error(error))
                return False
            items, nxt = result
            have = {c["id"] for c in self._contacts}
            merged = self._contacts + [c for c in items if c["id"] not in have]
            self._next_token = nxt
            self._app().cache.set(self._cache_key(), {"items": merged, "next": nxt})
            self._render(merged)
            return False

        run_async(work, done)

    # -- list -----------------------------------------------------------------
    def _render(self, contacts) -> None:
        self._contacts = list(contacts)
        self._by_id = {c["id"]: c for c in self._contacts}
        if not self._contacts:
            self._has_data = False
            self._show_empty()
            return
        if not self._has_data:
            clear_listbox(self._list)
        self._list_stack.set_visible_child_name("list")
        selected = [self._open_id] if self._open_id in self._by_id else []
        patch_listbox(self._list, self._contacts, lambda c: c["id"],
                      self._contact_row, self._update_row, selection=selected)
        self._has_data = True
        self._list.invalidate_headers()
        if self._open_id in self._by_id:
            self._show_card(self._by_id[self._open_id], reveal=False)

    def _contact_row(self, contact) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10,
                      margin_top=6, margin_bottom=6, margin_start=8, margin_end=8)
        row._avatar = Adw.Avatar(size=32, show_initials=True)
        box.append(row._avatar)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                       valign=Gtk.Align.CENTER)
        row._name = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        row._sub = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        row._sub.add_css_class("dim-label")
        row._sub.add_css_class("caption")
        text.append(row._name)
        text.append(row._sub)
        box.append(text)
        row.set_child(box)
        self._update_row(row, contact)
        return row

    def _update_row(self, row, contact) -> None:
        name = contact_display_name(contact) or _("Unnamed")
        row._cid = contact["id"]
        row._search = contact_search_key(contact)
        row._letter = section_letter(contact)
        row._name.set_label(name)  # plain Gtk.Label: no markup parsing
        sub = primary_email(contact) or contact.get("company") or (
            (contact.get("phones") or [{}])[0].get("number", ""))
        row._sub.set_label(sub)
        row._sub.set_visible(bool(sub))
        row._avatar.set_text(name)
        tex = self._photos.get(contact["id"])
        row._avatar.set_custom_image(tex)

    def _header_func(self, row, before) -> None:
        letter = getattr(row, "_letter", None)
        prev = getattr(before, "_letter", None) if before is not None else None
        if letter is None or letter == prev or self._query or self._search_query:
            row.set_header(None)
            return
        lbl = Gtk.Label(label=letter, xalign=0, margin_start=14, margin_top=8,
                        margin_bottom=2)
        lbl.add_css_class("heading")
        lbl.add_css_class("dim-label")
        row.set_header(lbl)

    def _filter_row(self, row) -> bool:
        search = getattr(row, "_search", None)
        if search is None:
            return not self._query
        return not self._query or self._query in search

    def _on_search_changed(self, entry) -> None:
        if self._suppress:
            return
        text = entry.get_text().strip()
        if not text and self._search_query:
            self._search_query = ""
            self._query = ""
            self._show_cached_or_placeholder()
            self._load()
            return
        self._query = text.lower()
        self._list.invalidate_filter()
        self._list.invalidate_headers()

    def _on_search_activate(self, entry) -> None:
        text = entry.get_text().strip()
        if not text or text == self._search_query:
            return
        self._search_query = text
        self._query = ""
        self._has_data = False
        self._set_placeholder(_("Searching…"))
        self._load()

    def visible_ids(self) -> list[str]:
        out = []
        child = self._list.get_first_child()
        while child is not None:
            if getattr(child, "_cid", None) and child.get_child_visible():
                out.append(child._cid)
            child = child.get_next_sibling()
        return out

    def _on_row_selected(self, _list, row) -> None:
        cid = getattr(row, "_cid", None) if row is not None else None
        if cid and cid != self._open_id:
            self.open_contact(cid)

    def _on_row_activated(self, _list, row) -> None:
        cid = getattr(row, "_cid", None)
        if cid:
            self.open_contact(cid)

    # -- card ------------------------------------------------------------------
    def open_contact(self, cid) -> None:
        contact = self._by_id.get(cid)
        if contact is None:
            return
        self._open_id = cid
        row = self._row_for(cid)
        if row is not None and not row.is_selected():
            self._list.select_row(row)  # row-selected sees cid == _open_id
        self._show_card(contact)
        self._fetch_photo(contact)

    def _show_card(self, contact, *, reveal: bool = True) -> None:
        editable = not is_read_only(contact)
        self._edit_btn.set_sensitive(editable)
        self._delete_btn.set_sensitive(editable)
        self._edit_btn.set_visible(editable)
        self._delete_btn.set_visible(editable)
        self._save_btn.set_visible(not editable)
        self._card.set_child(self._build_card(contact))
        if reveal:
            self._split.set_show_content(True)

    def _build_card(self, c) -> Gtk.Widget:
        name = contact_display_name(c) or _("Unnamed")
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                       margin_top=24, margin_bottom=24, margin_start=12,
                       margin_end=12)
        avatar = Adw.Avatar(size=96, text=name, show_initials=True,
                            halign=Gtk.Align.CENTER)
        avatar.set_custom_image(self._photos.get(c["id"]))
        self._card_avatar = avatar
        page.append(avatar)
        title = Gtk.Label(label=name, wrap=True, justify=Gtk.Justification.CENTER)
        title.add_css_class("title-1")
        page.append(title)
        role = " · ".join(x for x in (c.get("job_title"), c.get("department"),
                                      c.get("company")) if x)
        if role:
            sub = Gtk.Label(label=role, wrap=True, justify=Gtk.Justification.CENTER)
            sub.add_css_class("dim-label")
            page.append(sub)

        actions = Adw.WrapBox(child_spacing=8, line_spacing=8,
                              halign=Gtk.Align.CENTER)
        email = primary_email(c)
        if self._pick_fn is not None and email:
            add = Gtk.Button()
            add.add_css_class("pill")
            add.add_css_class("suggested-action")
            add.set_child(Adw.ButtonContent(icon_name="list-add-symbolic",
                                            label=_("Add to Recipients")))
            add.connect("clicked", lambda _b: self.pick_contact())
            actions.append(add)
        # Pick mode is about choosing recipients: no side trips from there.
        others = self._pick_fn is None
        for label, icon, cb, show in (
                (_("Email"), "mail-message-new-symbolic", self.email_contact,
                 bool(email) and others),
                (_("Chat"), "cloudy-chat-symbolic", self.chat_contact,
                 bool(email) and self.can_chat and others),
                (_("New Event"), "x-office-calendar-symbolic", self.event_with_contact,
                 bool(email) and others)):
            if not show:
                continue
            btn = Gtk.Button()
            btn.add_css_class("pill")
            content = Adw.ButtonContent(icon_name=icon, label=label)
            btn.set_child(content)
            btn.connect("clicked", lambda _b, f=cb: f())
            actions.append(btn)
        page.append(actions)

        emails = c.get("emails") or []
        if emails:
            group = Adw.PreferencesGroup(title=_("Email"))
            for e in emails:
                row = Adw.ActionRow(title=esc(e["address"]),
                                    subtitle=esc(e.get("label") or ""))
                row.set_title_selectable(True)
                row.add_suffix(self._copy_button(e["address"]))
                group.add(row)
            page.append(group)
        phones = c.get("phones") or []
        if phones:
            group = Adw.PreferencesGroup(title=_("Phone"))
            for p in phones:
                row = Adw.ActionRow(title=esc(p["number"]),
                                    subtitle=_PHONE_TITLES.get(p.get("type"), ""))
                row.set_title_selectable(True)
                row.add_suffix(self._copy_button(p["number"]))
                group.add(row)
            page.append(group)
        work = [(t, v) for t, v in ((_("Company"), c.get("company")),
                                    (_("Job Title"), c.get("job_title")),
                                    (_("Department"), c.get("department")),
                                    (_("Office"), c.get("office"))) if v]
        if work:
            group = Adw.PreferencesGroup(title=_("Work"))
            for t, v in work:
                row = Adw.ActionRow(title=esc(v), subtitle=t)
                row.set_title_selectable(True)
                group.add(row)
            page.append(group)
        if (c.get("notes") or "").strip():
            group = Adw.PreferencesGroup(title=_("Notes"))
            lbl = Gtk.Label(label=c["notes"].strip(), xalign=0, wrap=True,
                            selectable=True)
            lbl.add_css_class("card")
            lbl.set_margin_top(4)
            group.add(lbl)
            page.append(group)
        if c.get("groups") and self._groups:
            names = [g["name"] for g in self._groups if g["id"] in c["groups"]]
            if names:
                lbl = Gtk.Label(label=ngettext("In group: %s", "In groups: %s",
                                               len(names)) % ", ".join(names),
                                wrap=True, xalign=0)
                lbl.add_css_class("dim-label")
                lbl.add_css_class("caption")
                page.append(lbl)
        clamp = Adw.Clamp(maximum_size=560, child=page)
        return Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                  vexpand=True, child=clamp)

    def _copy_button(self, text: str) -> Gtk.Button:
        btn = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER,
                         tooltip_text=_("Copy"))
        btn.add_css_class("flat")

        def copy(*_a):
            self.get_clipboard().set(text)
            self._toast(_("Copied"))

        btn.connect("clicked", copy)
        return btn

    def _fetch_photo(self, contact) -> None:
        cid = contact["id"]
        if cid in self._photos:
            return
        self._photos[cid] = None  # one attempt per contact
        url = contact.get("photo_url") or ""
        source = contact.get("source") or SOURCE_MINE

        def work():
            if url:
                if not url.startswith("https://"):
                    return None
                import urllib.request

                req = urllib.request.Request(url, headers={"User-Agent": "Cloudy/1.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.read(2 * 1024 * 1024)
            client = self._client()
            if source == SOURCE_DIRECTORY:  # Graph /users/{id}/photo
                return client.user_photo(cid) if hasattr(client, "user_photo") else None
            if source != SOURCE_MINE:
                return None  # People-list ids aren't photo addressable
            return client.contact_photo(cid) if hasattr(client, "contact_photo") else None

        def done(data, error) -> bool:
            if error or not data:
                return False
            try:
                tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
            except GLib.Error:
                return False
            self._photos[cid] = tex
            row = self._row_for(cid)
            if row is not None:
                row._avatar.set_custom_image(tex)
            if cid == self._open_id and getattr(self, "_card_avatar", None):
                self._card_avatar.set_custom_image(tex)
            return False

        run_async(work, done)

    def _row_for(self, cid):
        child = self._list.get_first_child()
        while child is not None:
            if getattr(child, "_cid", None) == cid:
                return child
            child = child.get_next_sibling()
        return None

    # -- actions ------------------------------------------------------------------
    def _open_contact(self) -> dict | None:
        return self._by_id.get(self._open_id) if self._open_id else None

    def pick_contact(self) -> None:
        """Pick mode: hand the open contact to the caller."""
        c = self._open_contact()
        if c is None or self._pick_fn is None or not primary_email(c):
            return
        self._pick_fn(c)
        self._toast(_("Added %s") % (contact_display_name(c) or primary_email(c)))

    def save_to_my_contacts(self) -> None:
        """Copy a read-only (directory / frequent / other) entry into the
        saved, editable address book."""
        c = self._open_contact()
        if c is None:
            return
        fields = copy_fields(c)

        def done(_res, error) -> bool:
            if error:
                self._toast_error(_("Couldn't save the contact: %s"), error)
                return False
            invalidate_cached(self._app(), self._account.id, "contacts")
            self._toast(_("Saved to My Contacts"))
            return False

        run_async(lambda: self._client().create_contact(fields), done)

    def email_contact(self) -> None:
        c = self._open_contact()
        if not c or not primary_email(c):
            return
        from ..core.contacts import display_addr
        from .compose_view import compose_to

        compose_to(self._window, self._account,
                   to=display_addr(contact_display_name(c), primary_email(c)))

    def chat_contact(self) -> None:
        c = self._open_contact()
        if not c or not primary_email(c) or not self.can_chat:
            return
        from .chat_compose import ChatComposeWindow

        app, account = self._app(), self._account

        def create(recipients, topic, text):
            from .clients import build_account_client

            client = build_account_client(app, account)
            if len(recipients) > 1:
                return client.start_group_chat(recipients, topic, text)
            return client.start_chat(recipients[0], text)

        def created(chat_id):
            app.cache.invalidate(prefix=f"{account.id}:chats")
            if chat_id and hasattr(self._window, "open_chat"):
                self._window.open_chat(account, chat_id)

        ChatComposeWindow(self._window, account, create_fn=create,
                          on_created=created, to=primary_email(c)).present()

    def event_with_contact(self) -> None:
        c = self._open_contact()
        if not c or not primary_email(c):
            return
        from .event_compose import EventWindow

        app, account = self._app(), self._account

        def create(**fields):
            from .clients import build_account_client

            result = build_account_client(app, account).create_event(**fields)
            invalidate_cached(app, account.id, "events")
            return result

        EventWindow(self._window, on_calendar=account.display_name,
                    create_fn=create, provider=account.provider,
                    self_email=account.display_name,
                    initial={"attendees": [{"email": primary_email(c),
                                            "name": contact_display_name(c),
                                            "type": "required"}]}).present()

    def new_contact(self) -> None:
        from .contact_editor import ContactEditorWindow

        group = self._group_id

        def save(fields):
            return self._client().create_contact(fields, group_id=group)

        ContactEditorWindow(self._window, save_fn=save,
                            on_saved=self._on_saved).present()

    def edit_contact(self) -> None:
        c = self._open_contact()
        if c is None or is_read_only(c):
            return
        from .contact_editor import ContactEditorWindow

        cid = c["id"]

        def save(fields):
            return self._client().update_contact(cid, fields)

        ContactEditorWindow(self._window, save_fn=save, contact=c,
                            on_saved=self._on_saved).present()

    def _on_saved(self, contact) -> None:
        invalidate_cached(self._app(), self._account.id, "contacts")
        self._toast(_("Contact saved"))
        if self._source != SOURCE_MINE:
            return  # saved into My Contacts; the server list shown is unchanged
        if contact.get("id"):
            items = [x for x in self._contacts if x["id"] != contact["id"]]
            items.append(contact)
            from ..core.contacts import contact_sort_key

            items.sort(key=contact_sort_key)
            self._open_id = contact["id"]
            self._photos.pop(contact["id"], None)
            self._render(items)
            self.open_contact(contact["id"])
        self._load()

    def confirm_delete(self) -> None:
        c = self._open_contact()
        if c is None or is_read_only(c):
            return
        dialog = Adw.AlertDialog(
            heading=_("Delete Contact?"),
            body=_("%s will be removed from your address book.")
            % esc(contact_display_name(c) or _("This contact")),
            body_use_markup=True)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, r: r == "delete" and self.delete_contact(c["id"]))
        dialog.present(self)

    def delete_contact(self, cid) -> None:
        def done(_r, error) -> bool:
            if error:
                self._toast_error(_("Couldn't delete the contact: %s"), error)
                return False
            invalidate_cached(self._app(), self._account.id, "contacts")
            self._toast(_("Contact deleted"))
            if self._open_id == cid:
                self._clear_card()
            self._render([x for x in self._contacts if x["id"] != cid])
            return False

        run_async(lambda: self._client().delete_contact(cid), done)
