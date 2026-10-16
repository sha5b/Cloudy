# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""The Contacts window: an account's people in their own non-modal window.

Contacts used to be a sixth tab in the account header; it is reference
material you look things up in while writing mail or planning a meeting, so
it opens beside the main window instead (the account header's people button,
the command palette, ``window.open_account_tab(account, "contacts")``).
One window per account — opening it again presents the existing one. The
composer's address-book button opens a separate *pick mode* window whose
card has **Add to Recipients**.

The window size is remembered in ``~/.config/cloudy/contacts-window.json``
(UI state kept out of GSettings, like ``mail-view.json``).
"""

from __future__ import annotations

import json
import os
from gettext import gettext as _

from gi.repository import Adw, GLib, Gtk

from .contacts_view import ContactsView

#: Below this the list/card split shows one pane at a time.
SPLIT_BREAKPOINT = "max-width: 640sp"
DEFAULT_SIZE = (960, 680)
MIN_SIZE = (360, 294)


def window_prefs_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return os.path.join(base, "cloudy", "contacts-window.json")


def load_size(path: str | None = None) -> tuple[int, int]:
    try:
        with open(path or window_prefs_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        w, h = int(data.get("width", 0)), int(data.get("height", 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return DEFAULT_SIZE
    if w < MIN_SIZE[0] or h < MIN_SIZE[1]:
        return DEFAULT_SIZE
    return w, h


def store_size(width: int, height: int, path: str | None = None) -> None:
    path = path or window_prefs_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"width": int(width), "height": int(height)}, fh)
        os.replace(tmp, path)
    except OSError:
        pass  # UI state only


class ContactsWindow(Adw.Window):
    __gtype_name__ = "CloudyContactsWindow"

    def __init__(self, window, account, *, pick_fn=None):
        # Not transient_for: an independent toplevel the user can park beside
        # the main window (GNOME treats transient windows as dialogs).
        super().__init__(modal=False)
        app = window.get_application() if hasattr(window, "get_application") else None
        if app is not None:
            self.set_application(app)
        self._account = account
        title = _("Choose Recipients") if pick_fn else _("Contacts")
        self.set_title(f"{title} — {account.display_name}")
        self.set_size_request(*MIN_SIZE)
        self.set_default_size(*load_size())

        self._overlay = Adw.ToastOverlay()
        self.view = ContactsView(window, account, standalone=True,
                                 toast=self.add_toast, pick_fn=pick_fn)
        self._overlay.set_child(self.view)
        self.set_content(self._overlay)

        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(SPLIT_BREAKPOINT))
        narrow.add_setter(self.view._split, "collapsed", True)
        self.add_breakpoint(narrow)

        keys = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)
        keys.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string("Escape"),
            action=Gtk.CallbackAction.new(lambda *_a: (self.close(), True)[1])))
        keys.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string("<Control>f"),
            action=Gtk.CallbackAction.new(self._focus_search)))
        self.add_controller(keys)
        self.connect("close-request", self._on_close_request)
        # Start in the search field: typing filters straight away, and a list
        # row taking the initial focus would select (and, on a narrow window,
        # open) the first contact.
        self.set_focus(self.view._search)

    @property
    def account(self):
        return self._account

    def add_toast(self, message: str) -> None:
        self._overlay.add_toast(Adw.Toast(title=message, use_markup=False))

    def _focus_search(self, *_args) -> bool:
        self.view._search.grab_focus()
        return True

    def _on_close_request(self, *_args) -> bool:
        if not self.is_maximized():
            w, h = self.get_default_size()
            GLib.idle_add(lambda: (store_size(w, h), False)[1])
        return False
