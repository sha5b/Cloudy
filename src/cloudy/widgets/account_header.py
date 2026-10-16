# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""The account header's surfaces beyond the tab switcher.

The header used to switch between seven tabs (Activity, Files, Mail,
Calendar, Contacts, Chat, Board) — too many to read at a glance, and too
wide to lay out evenly. Now:

* **Tabs** (``TAB_ORDER``): Files, Mail, Calendar, Chat, Board — at most
  five, in a ``Adw.ViewSwitcher`` (a bottom ``ViewSwitcherBar`` on narrow
  windows). An account opens on Mail, or on the tab last used for it.
* **Activity** — the header's bell (``BellButton``) with a badge of what
  needs you (``activity_view.attention_count``). It toggles an
  ``Adw.OverlaySplitView`` sidebar on the right holding the ``ActivityView``;
  on narrow windows the panel overlays the whole page.
* **Contacts** — the header's people button opens the account's contacts in
  their own non-modal window (``contacts_window.ContactsWindow``).

``open_account_tab(account, name)`` still accepts "activity" and "contacts"
(dashboard, command palette and notification deep links) and routes them to
these surfaces. The routing lives in :class:`AccountSurfacesMixin` so it is
unit-testable without the window's compiled template.
"""

from __future__ import annotations

from datetime import datetime, timezone
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Gtk

#: The account header's tabs, in display order.
TAB_ORDER = ("files", "mail", "calendar", "chat", "teams")
#: Shown when no tab has been used for the account yet.
DEFAULT_TAB = "mail"
#: Deep-link names that open header surfaces instead of tabs.
HEADER_SURFACES = ("activity", "contacts")


def account_tabs(caps, *, is_personal: bool = False) -> list[str]:
    """The tabs an account shows, in ``TAB_ORDER``. Consumer accounts have
    no Teams Chat / channels API, so Chat and Board are dropped for them.
    Activity and Contacts are never tabs."""
    caps = set(caps or ())
    if is_personal:
        caps -= {"chat", "teams"}
    return [key for key in TAB_ORDER if key in caps]


def initial_tab(tabs, remembered: str | None = None) -> str | None:
    """The tab to open: the remembered one, else Mail, else the first."""
    if remembered in tabs:
        return remembered
    if DEFAULT_TAB in tabs:
        return DEFAULT_TAB
    return tabs[0] if tabs else None


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class BellButton(Gtk.Overlay):
    """The header's Activity toggle with a numeric badge (hidden at 0)."""

    __gtype_name__ = "CloudyBellButton"

    def __init__(self):
        super().__init__()
        self.button = Gtk.ToggleButton(icon_name="preferences-system-notifications-symbolic",
                                       tooltip_text=_("Activity"))
        self.button.update_property([Gtk.AccessibleProperty.LABEL], [_("Activity")])
        self.set_child(self.button)
        self.badge = Gtk.Label(halign=Gtk.Align.END, valign=Gtk.Align.START,
                               can_target=False, visible=False)
        self.badge.add_css_class("cloudy-badge")
        self.badge.add_css_class("cloudy-bell-badge")
        self.badge.add_css_class("numeric")
        self.add_overlay(self.badge)
        self.count = 0

    def set_count(self, count: int) -> None:
        self.count = max(0, int(count or 0))
        self.badge.set_text(str(self.count) if self.count < 100 else "99+")
        self.badge.set_visible(self.count > 0)
        if self.count:
            tip = ngettext("Activity — %d item needs you",
                           "Activity — %d items need you", self.count) % self.count
        else:
            tip = _("Activity")
        self.button.set_tooltip_text(tip)


class AccountSurfacesMixin:
    """Activity panel + Contacts window plumbing for ``CloudyWindow``.

    Expects the host to provide ``_select_sidebar_account(account_id)``,
    ``_account_shown``, ``_account_stack`` (the tabs' ``Adw.ViewStack``),
    ``_activity_split`` (the panel's ``Adw.OverlaySplitView`` or ``None``)
    and ``_bell`` (a :class:`BellButton` or ``None``)."""

    _activity_split = None
    _bell = None

    def _surfaces_init(self) -> None:
        self._activity_seen: dict = {}      # account id -> ISO stamp
        self._activity_items: dict = {}     # account id -> last feed
        self._contacts_windows: dict = {}   # account id -> ContactsWindow

    # -- deep links -------------------------------------------------------
    def open_account_tab(self, account, tab) -> None:
        """Show an account and switch to one of its tabs. "activity" opens
        the header's Activity panel and "contacts" the Contacts window (they
        used to be tabs; dashboard / palette / notification links still use
        those names)."""
        self._select_sidebar_account(account.id)
        if self._account_shown != account.id:
            return
        if tab == "activity":
            self.show_activity(True)
        elif tab == "contacts":
            self.open_contacts(account)
        elif self._account_stack is not None:
            if self._account_stack.get_child_by_name(tab) is not None:
                self._account_stack.set_visible_child_name(tab)

    # -- Activity panel ------------------------------------------------------
    def show_activity(self, show: bool = True) -> None:
        split = self._activity_split
        if split is not None:
            split.set_show_sidebar(bool(show))

    def _on_activity_shown(self, account_id: str, shown: bool) -> None:
        """Opening the panel marks mentions/reactions seen (the badge keeps
        counting invitations until they're answered)."""
        if shown:
            self._activity_seen[account_id] = now_iso()
            self._update_bell(account_id)

    def _on_activity_items(self, account_id: str, items) -> None:
        self._activity_items[account_id] = list(items or [])
        self._update_bell(account_id)

    def bell_count(self, account_id: str) -> int:
        from .activity_view import attention_count

        items = self._activity_items.get(account_id)
        if items is None:
            # Feed not loaded yet: seed from the notifier's invite sweep.
            app = self.get_application() if hasattr(self, "get_application") else None
            notifier = getattr(app, "notifier", None)
            fn = getattr(notifier, "pending_invites_count", None)
            try:
                return int(fn(account_id)) if fn is not None else 0
            except Exception:  # noqa: BLE001 - a badge must never break the header
                return 0
        return attention_count(items, self._activity_seen.get(account_id, ""))

    def _update_bell(self, account_id: str) -> None:
        if self._bell is not None and account_id == self._account_shown:
            self._bell.set_count(self.bell_count(account_id))

    # -- Contacts window -----------------------------------------------------
    def open_contacts(self, account, *, pick_fn=None, source: str | None = None):
        """Present the account's Contacts window (one per account), or a
        fresh pick-mode window when ``pick_fn`` is given."""
        from .contacts_window import ContactsWindow

        if pick_fn is None:
            win = self._contacts_windows.get(account.id)
            if win is None:
                win = ContactsWindow(self, account)
                self._contacts_windows[account.id] = win
                win.connect("close-request", lambda *_a, aid=account.id:
                            (self._contacts_windows.pop(aid, None), False)[1])
        else:
            win = ContactsWindow(self, account, pick_fn=pick_fn)
        if source:
            win.view.set_source(source)
        win.present()
        return win
