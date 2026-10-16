# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Recipient field with a suggestion popover (replaces GtkEntryCompletion).

``RecipientEntry`` is a plain ``Gtk.Entry`` — callers keep reading/writing its
text — plus a custom suggestion popover fed by a :class:`RecipientSource`:

* every saved contact (all pages) + the People/"other contacts" relevance list
  + contact groups, cached on ``app.cache`` under ``<account>:contacts:pool``
  (stale-while-revalidate);
* the organisation **Directory** as the Contacts window last loaded it
  (``<account>:contacts:list:directory``), when it's cached;
* **live directory search as you type** (Microsoft ``/me/people?$search``,
  Google Workspace ``searchDirectoryPeople``), debounced 250 ms, off-thread,
  and guarded so a slow answer for an older query never replaces a newer one.

Keyboard: Up/Down move, Enter or Tab pick, Escape closes the popover (the key
does NOT reach the window, so it doesn't close the composer). Several
recipients may be separated by ``,`` or ``;``. Picking a contact group with no
address of its own (Google group, Outlook contact folder) expands it into its
members; a distribution list / M365 group with an address is inserted as-is
(the server expands it on delivery) — Ctrl+Enter or its row's Expand button
expands it into its members instead.
"""

from __future__ import annotations

from gettext import gettext as _

from gi.repository import GLib, Gdk, Gtk, Pango

from ..core.contacts import (
    candidate_label,
    candidates_from_contacts,
    current_token,
    merge_candidates,
    rank_candidates,
    recipient_addresses,
    replace_token,
    split_head,
)
from .source_nav import run_async

DEBOUNCE_MS = 250
MAX_SUGGESTIONS = 8
MIN_REMOTE_CHARS = 2


def pool_key(account) -> str:
    return f"{account.id}:contacts:pool"


def directory_key(account) -> str:
    """The Contacts window's cached Directory list (see ContactsView)."""
    return f"{account.id}:contacts:list:directory"


class RecipientSource:
    """Where an account's recipient suggestions come from. One instance can
    feed several entries (the composer's To/Cc/Bcc share one). The blocking
    ``search``/``expand`` run on worker threads (the entry calls them through
    ``run_async``)."""

    def __init__(self, app, account):
        self._app = app
        self._account = account
        self._pool: list[dict] = []
        self._listeners: list = []
        self._loading = False
        self.remote_enabled = True

    # -- the local pool -----------------------------------------------------
    def candidates(self) -> list[dict]:
        return self._pool

    def connect_changed(self, callback) -> None:
        self._listeners.append(callback)

    def _directory(self) -> list[dict]:
        cache = getattr(self._app, "cache", None)
        cached = cache.get(directory_key(self._account)) if cache is not None else None
        data = cached[0] if cached else None
        items = data.get("items") if isinstance(data, dict) else None
        return candidates_from_contacts(items or [], kind="directory")

    def _set_pool(self, contacts) -> None:
        self._pool = merge_candidates(candidates_from_contacts(contacts),
                                      self._directory())
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001 - a dead entry must not break others
                pass

    def load(self) -> None:
        """Render the cached pool at once, then revalidate it off-thread when
        stale. Failures (e.g. a missing People scope) are silent: suggestions
        are a nicety and the field still takes typed addresses."""
        cache = getattr(self._app, "cache", None)
        key = pool_key(self._account)
        cached = cache.get(key) if cache is not None else None
        if cached is not None:
            self._set_pool(cached[0])
            if cached[1]:
                return
        elif self._directory():
            self._set_pool([])  # the directory alone until the pool arrives
        if self._loading:
            return
        self._loading = True

        def done(contacts, error) -> bool:
            self._loading = False
            if error or contacts is None:
                return False
            if cache is not None:
                cache.set(key, contacts)
            self._set_pool(contacts)
            return False

        run_async(lambda: self._client().list_contacts(), done)

    def _client(self):
        from .clients import build_account_client

        return build_account_client(self._app, self._account)

    # -- worker-thread calls ------------------------------------------------
    def search(self, query: str) -> list[dict]:
        client = self._client()
        if not hasattr(client, "search_directory"):
            return []
        return client.search_directory(query)

    def expand(self, cand: dict) -> list[dict]:
        client = self._client()
        if not hasattr(client, "expand_group"):
            return []
        return client.expand_group(cand)


class RecipientEntry(Gtk.Entry):
    __gtype_name__ = "CloudyRecipientEntry"

    def __init__(self, source: RecipientSource | None = None, **kwargs):
        kwargs.setdefault("hexpand", True)
        kwargs.setdefault("input_purpose", Gtk.InputPurpose.EMAIL)
        super().__init__(**kwargs)
        self._source = None
        self._items: list[dict] = []      # the suggestions shown, in order
        self._selected = -1
        self._remote: dict = {}           # query -> directory results
        self._gen = 0                     # bumps on every keystroke
        self._debounce_id = 0
        self._suppress = False
        self.on_error = None              # optional callback(str) for toasts

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE,
                                 activate_on_single_click=True)
        self._list.add_css_class("navigation-sidebar")
        self._list.set_can_focus(False)
        self._list.connect("row-activated", self._on_row_activated)
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    propagate_natural_height=True,
                                    max_content_height=340, min_content_width=260)
        scroll.set_child(self._list)
        self._popover = Gtk.Popover(autohide=False, has_arrow=False,
                                    position=Gtk.PositionType.BOTTOM,
                                    halign=Gtk.Align.START)
        self._popover.set_can_focus(False)
        self._popover.add_css_class("cloudy-recipient-popover")
        self._popover.set_child(scroll)
        self._popover.set_parent(self)
        self.connect("destroy", self._on_destroy)

        self.connect("changed", self._on_changed)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_a: GLib.timeout_add(180, self._hide_later))
        self.add_controller(focus)
        if source is not None:
            self.set_source(source)

    # -- address book (Contacts window in pick mode) ------------------------------
    def enable_address_book(self, open_fn) -> None:
        """Show an address-book icon in the field; clicking it calls
        ``open_fn(self.add_recipient)`` (the composer opens the Contacts
        window in pick mode with that callback)."""
        self.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY,
                                     "x-office-address-book-symbolic")
        self.set_icon_tooltip_text(Gtk.EntryIconPosition.SECONDARY,
                                   _("Choose from Contacts"))
        self.set_icon_activatable(Gtk.EntryIconPosition.SECONDARY, True)
        self.connect("icon-release", lambda _e, pos: (
            pos == Gtk.EntryIconPosition.SECONDARY and open_fn(self.add_recipient)))

    def add_recipient(self, contact: dict) -> None:
        """Append a picked contact (``Name <address>``) after the recipients
        already in the field."""
        from ..core.contacts import contact_display_name, display_addr, primary_email

        addr = primary_email(contact) if "emails" in contact else contact.get("email")
        if not addr or addr.lower() in {a.lower() for a in recipient_addresses(
                self.get_text())}:
            return
        label = display_addr(contact_display_name(contact) if "emails" in contact
                             else contact.get("name") or "", addr)
        head = self.get_text().rstrip()
        if head and head[-1] not in ",;":
            head += ","
        self._suppress = True
        self.set_text(f"{head} {label}, " if head else f"{label}, ")
        self._suppress = False
        self.set_position(-1)

    # -- plumbing ------------------------------------------------------------
    def set_source(self, source: RecipientSource) -> None:
        self._source = source
        source.connect_changed(self._on_pool_changed)

    def do_size_allocate(self, width, height, baseline):
        Gtk.Entry.do_size_allocate(self, width, height, baseline)
        if self._popover.get_visible():
            self._popover.present()

    def _on_destroy(self, *_a) -> None:
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        if self._popover.get_parent() is not None:
            self._popover.unparent()

    def _hide_later(self) -> bool:
        if not self.has_focus() and not (
                self.get_root() is not None
                and self.get_root().get_focus() is self.get_delegate()):
            self.hide_suggestions()
        return False

    def _on_pool_changed(self) -> None:
        if self.get_root() is not None and self.has_focus():
            self._refresh()

    # -- suggestions -----------------------------------------------------------
    def token(self) -> str:
        return current_token(self.get_text())

    def _exclude(self) -> list[str]:
        return recipient_addresses(split_head(self.get_text())[0])

    def suggestions_for(self, query: str) -> list[dict]:
        """Local matches first (instant), then directory hits for ``query``
        that aren't already listed."""
        pool = self._source.candidates() if self._source else []
        exclude = self._exclude()
        local = rank_candidates(pool, query, limit=MAX_SUGGESTIONS, exclude=exclude)
        remote = rank_candidates(self._remote.get(query.lower(), []), query,
                                 limit=MAX_SUGGESTIONS, exclude=exclude)
        return merge_candidates(local, remote)[:MAX_SUGGESTIONS]

    def _on_changed(self, _entry) -> None:
        if self._suppress:
            return
        self._gen += 1
        self._refresh()
        self._schedule_remote()

    def _refresh(self) -> None:
        query = self.token()
        items = self.suggestions_for(query) if query else []
        self._show(items)

    def _schedule_remote(self) -> None:
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        query = self.token()
        if (self._source is None or not self._source.remote_enabled
                or len(query) < MIN_REMOTE_CHARS
                or query.lower() in self._remote):
            return
        gen = self._gen
        self._debounce_id = GLib.timeout_add(DEBOUNCE_MS, self._fire_remote,
                                             gen, query)

    def _fire_remote(self, gen: int, query: str) -> bool:
        self._debounce_id = 0
        if gen != self._gen:
            return False  # typed on; a newer timer is pending
        source = self._source
        run_async(lambda: source.search(query),
                  lambda res, err: self._on_remote(gen, query, res, err))
        return False

    def _on_remote(self, gen: int, query: str, results, error) -> bool:
        if error or results is None:
            return False  # directory search degrades silently
        self._remote[query.lower()] = list(results)
        # Stale-result guard: only redraw when the field still shows the query
        # this answer belongs to (a newer keystroke wins).
        if gen == self._gen or self.token().lower() == query.lower():
            self._refresh()
        return False

    # -- popover ----------------------------------------------------------------
    def _show(self, items: list[dict]) -> None:
        self._items = items
        self._selected = 0 if items else -1
        child = self._list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._list.remove(child)
            child = nxt
        for cand in items:
            self._list.append(self._row(cand))
        if items:
            self._list.select_row(self._list.get_row_at_index(0))
            if self.get_mapped():
                self._popover.set_size_request(max(260, self.get_width()), -1)
                self._popover.popup()
        else:
            self._popover.popdown()

    def hide_suggestions(self) -> None:
        self._items = []
        self._selected = -1
        self._popover.popdown()

    def suggestions_visible(self) -> bool:
        return bool(self._items)

    def _row(self, cand: dict) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(focusable=False)
        row._cand = cand
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                      margin_top=4, margin_bottom=4, margin_start=6, margin_end=6)
        icon = {"group": "system-users-symbolic",
                "directory": "network-workgroup-symbolic"}.get(
                    cand.get("kind"), "avatar-default-symbolic")
        box.append(Gtk.Image.new_from_icon_name(icon))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        name = Gtk.Label(label=cand.get("name") or cand.get("email") or "",
                         xalign=0, ellipsize=Pango.EllipsizeMode.END)
        text.append(name)
        sub = cand.get("email") or (_("Contact group — pick to add its members")
                                    if cand.get("kind") == "group" else "")
        if sub and sub != cand.get("name"):
            lbl = Gtk.Label(label=sub, xalign=0, ellipsize=Pango.EllipsizeMode.END)
            lbl.add_css_class("dim-label")
            lbl.add_css_class("caption")
            text.append(lbl)
        box.append(text)
        if cand.get("kind") == "group" and cand.get("email"):
            expand = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text=_("Add Members Instead (Ctrl+Enter)"),
                                focusable=False)
            expand.add_css_class("flat")
            expand.connect("clicked", lambda *_a, c=cand: self.accept(c, expand=True))
            box.append(expand)
        row.set_child(box)
        return row

    def move(self, delta: int) -> None:
        if not self._items:
            return
        self._selected = (self._selected + delta) % len(self._items)
        row = self._list.get_row_at_index(self._selected)
        if row is not None:
            self._list.select_row(row)

    def selected_candidate(self) -> dict | None:
        if 0 <= self._selected < len(self._items):
            return self._items[self._selected]
        return None

    def _on_row_activated(self, _list, row) -> None:
        cand = getattr(row, "_cand", None)
        if cand is not None:
            self.accept(cand)
        self.grab_focus_without_selecting()

    def _on_key(self, _ctrl, keyval, _code, state) -> bool:
        if not self._items:
            return False
        if keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
            self.move(+1)
            return True
        if keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
            self.move(-1)
            return True
        if keyval == Gdk.KEY_Escape:
            self.hide_suggestions()
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_Tab,
                      Gdk.KEY_ISO_Left_Tab):
            cand = self.selected_candidate()
            if cand is None:
                return False
            ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
            self.accept(cand, expand=ctrl)
            return True
        return False

    # -- picking -----------------------------------------------------------------
    def _set_text_quiet(self, text: str) -> None:
        self._suppress = True
        try:
            self.set_text(text)
            self.set_position(-1)
        finally:
            self._suppress = False

    def accept(self, cand: dict, *, expand: bool = False) -> None:
        """Insert ``cand`` in place of the segment being typed. Groups without
        an address (and any group with ``expand``) become their members."""
        self.hide_suggestions()
        if cand.get("kind") == "group" and (expand or not cand.get("email")):
            self._expand(cand)
            return
        self._set_text_quiet(replace_token(self.get_text(), candidate_label(cand)))

    def _expand(self, cand: dict) -> None:
        source = self._source
        if source is None:
            return
        typed = self.get_text()
        self._set_text_quiet(replace_token(typed, _("Adding %s…") % (
            cand.get("name") or cand.get("email"))).rstrip(", "))

        def done(members, error) -> bool:
            # Put back what was typed, then append the members.
            if error or not members:
                fallback = candidate_label(cand) if cand.get("email") else ""
                self._set_text_quiet(replace_token(typed, fallback)
                                     if fallback else typed)
                if self.on_error is not None:
                    self.on_error(_("Couldn't list the members of %s.")
                                  % (cand.get("name") or cand.get("email")))
                return False
            have = {a.lower() for a in recipient_addresses(typed)}
            labels = [candidate_label(m) for m in members
                      if (m.get("email") or "").lower() not in have]
            self._set_text_quiet(replace_token(typed, labels))
            return False

        run_async(lambda: source.expand(cand), done)
