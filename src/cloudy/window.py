# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""The main application window, loaded from the Blueprint-compiled template."""

import threading
from gettext import gettext as _

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from .core.interfaces import capabilities_of
from .widgets.account_header import (
    AccountSurfacesMixin,
    BellButton,
    account_tabs,
    initial_tab,
)

RESOURCE_PREFIX = "/io/github/sha5b/Cloudy"


def N_(message: str) -> str:
    """Mark a string for translation; it is translated where it is shown."""
    return message


# Responsive thresholds (sp, so they follow the text-scaling factor).
#: Below this an account's tab switcher moves from the header to a bottom bar
#: (and the Activity panel covers the whole page).
SWITCHER_BREAKPOINT = "max-width: 560sp"
#: Below this the Activity panel overlays the tabs instead of sitting beside
#: them (a tab next to a 360 px panel would drop under its own minimum).
ACTIVITY_OVERLAY_BREAKPOINT = "max-width: 920sp"
#: Below this the header's five tabs stack icon over label (Adw's narrow
#: switcher) instead of ellipsizing "Cal…" / "Bo…" side by side.
COMPACT_TABS_BREAKPOINT = "max-width: 760sp"
#: Below this a tab's own list/detail split collapses to one pane at a time.
SPLIT_BREAKPOINT = "max-width: 640sp"
#: Smallest size a tab or the Overview is laid out at (phone width).
MIN_PANE = (360, 200)
#: Tabs that can't lay out narrower than their natural width yet; they scroll
#: sideways instead of collapsing. Empty now that the Calendar's grid header
#: wraps and its collapsed agenda has a "Show Calendar" button.
NON_RESPONSIVE_TABS: frozenset = frozenset()

# Capability key -> (translated label, symbolic icon). Tabs are Files, Mail,
# Calendar, Chat and Board (account_header.TAB_ORDER); Activity (the header
# bell) and Contacts (the header people button → its own window) are listed
# for the command palette and status pages.
CAPABILITY_UI = {
    "activity": (_("Activity"), "preferences-system-notifications-symbolic"),
    "files": (_("Files"), "folder-symbolic"),
    "mail": (_("Mail"), "mail-unread-symbolic"),
    "calendar": (_("Calendar"), "x-office-calendar-symbolic"),
    "contacts": (_("Contacts"), "system-users-symbolic"),
    "chat": (_("Chat"), "cloudy-chat-symbolic"),
    # Team channels + notebooks. Called "Board" so it doesn't read as a
    # shortcut to the Teams app — Cloudy *is* the client.
    "teams": (_("Board"), "cloudy-board-symbolic"),
}


@Gtk.Template(resource_path=f"{RESOURCE_PREFIX}/ui/window.ui")
class CloudyWindow(AccountSurfacesMixin, Adw.ApplicationWindow):
    __gtype_name__ = "CloudyWindow"

    toast_overlay = Gtk.Template.Child()
    split_view = Gtk.Template.Child()
    sidebar_list = Gtk.Template.Child()
    content_nav = Gtk.Template.Child()

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        app = self.get_application()
        self._settings: Gio.Settings = app.settings
        self._registry = app.registry
        self._engine = app.engine

        self._surfaces_init()
        self._clear_account_views()
        self._account_shown = None
        self._last_tab: dict = {}  # account id -> last-viewed tab name
        self._mail_folder_by_account: dict = {}  # account id -> last mail folder id
        self._account_badges: dict = {}  # account id -> unread-mail Gtk.Label
        self._account_chat_badges: dict = {}  # account id -> unread-chat Gtk.Label

        self._bind_window_state()
        self._setup_shortcuts_action()
        self._setup_surface_actions()
        self.connect("close-request", self._on_close_request)
        self.sidebar_list.connect("row-selected", self._on_row_selected)
        # Clicking the already-selected row emits no row-selected; on a
        # collapsed (narrow) window it must still bring its page forward.
        self.sidebar_list.connect("row-activated",
                                  lambda *_: self.split_view.set_show_content(True))
        self._registry.connect("changed", lambda *_: self._refresh_sidebar())
        self._refresh_sidebar()

    def _bind_window_state(self) -> None:
        self._settings.bind(
            "window-width", self, "default-width", Gio.SettingsBindFlags.DEFAULT
        )
        self._settings.bind(
            "window-height", self, "default-height", Gio.SettingsBindFlags.DEFAULT
        )
        self._settings.bind(
            "window-maximized", self, "maximized", Gio.SettingsBindFlags.DEFAULT
        )

    # -- keyboard shortcuts dialog ---------------------------------------
    def _setup_shortcuts_action(self) -> None:
        """``win.shortcuts`` (Ctrl+?) shows every keyboard shortcut. The menu
        item used to point at ``win.show-help-overlay``, which nothing
        provided, so it was permanently greyed out."""
        if not hasattr(Adw, "ShortcutsDialog"):  # libadwaita < 1.8
            return
        action = Gio.SimpleAction.new("shortcuts", None)
        action.connect("activate", lambda *_: self.show_shortcuts())
        self.add_action(action)
        app = self.get_application()
        if app is not None:
            app.set_accels_for_action("win.shortcuts", ["<primary>question"])

    def _setup_surface_actions(self) -> None:
        """``win.activity`` toggles the shown account's Activity panel (the
        header bell); ``win.contacts`` opens its Contacts window."""
        def toggle_activity(*_a):
            split = self._activity_split
            if split is not None:
                self.show_activity(not split.get_show_sidebar())

        def contacts(*_a):
            account = self._registry.get(self._account_shown or "")
            if account is not None and account.signed_in:
                self.open_contacts(account)

        for name, cb, accel in (("activity", toggle_activity, "<primary><shift>a"),
                                ("contacts", contacts, "<primary><shift>c")):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", cb)
            self.add_action(action)
            app = self.get_application()
            if app is not None:
                app.set_accels_for_action(f"win.{name}", [accel])

    #: (section title, [(accelerator, description), ...]) for the dialog.
    SHORTCUTS = (
        (N_("General"), (
            ("<primary>k", N_("Go to anything (command palette)")),
            ("<primary><shift>a", N_("Show or hide Activity")),
            ("<primary><shift>c", N_("Open Contacts")),
            ("<primary>comma", N_("Preferences")),
            ("<primary>question", N_("Keyboard shortcuts")),
            ("<primary>q", N_("Quit")),
        )),
        (N_("Mail"), (
            ("<primary>n", N_("New message")),
            ("<primary>r", N_("Reply")),
            ("<primary><shift>r", N_("Reply all")),
            ("<primary>f", N_("Search")),
            ("<primary>i", N_("Mark as read")),
            ("<primary>u", N_("Mark as unread")),
            ("Insert", N_("Flag or unflag")),
            ("e", N_("Archive")),
            ("<primary><shift>v", N_("Move to folder")),
            ("Delete", N_("Delete")),
            ("<primary>a", N_("Select all")),
        )),
        (N_("Editors"), (
            ("<primary>Return", N_("Send or save")),
            ("Escape", N_("Close a message or event window, or the composer")),
        )),
        (N_("Calendar and Files"), (
            ("Delete", N_("Delete the selected events or move files to the trash")),
        )),
    )

    def show_shortcuts(self) -> None:
        dialog = Adw.ShortcutsDialog()
        for title, items in self.SHORTCUTS:
            section = Adw.ShortcutsSection(title=_(title))
            for accel, label in items:
                section.add(Adw.ShortcutsItem(title=_(label), accelerator=accel))
            dialog.add(section)
        dialog.present(self)

    def _on_close_request(self, *_args) -> bool:
        """Closing the window hides it and keeps Cloudy running in the
        background (Quit with Ctrl+Q or GNOME's Background Apps menu to exit).
        When background mode is off, fall through to a normal close."""
        app = self.get_application()
        if app is not None and app.wants_background():
            app.enter_background(self)
            return True  # handled: don't destroy the window
        return False

    # -- sidebar ----------------------------------------------------------
    def _refresh_sidebar(self) -> None:
        self._account_badges.clear()  # rows are rebuilt; drop stale widget refs
        self._account_chat_badges.clear()
        self.sidebar_list.remove_all()
        if not self._registry.is_empty():
            self.sidebar_list.append(self._make_overview_row())
        for account in self._registry.accounts():
            self.sidebar_list.append(self._make_account_row(account))

        if self._registry.is_empty():
            self.content_nav.pop_to_tag("welcome")

    def _make_overview_row(self) -> Gtk.ListBoxRow:
        row = Adw.ActionRow(title=_("Overview"), subtitle=_("Your day at a glance"))
        row.add_prefix(Gtk.Image.new_from_icon_name("view-grid-symbolic"))
        row.set_activatable(True)
        row._overview = True
        return row

    def _make_account_row(self, account) -> Gtk.ListBoxRow:
        from .widgets.format import esc

        module = self._engine.get(account.module_id)
        icon = module.icon_name if module else "avatar-default-symbolic"
        if module is not None and not self._engine.is_enabled(account.module_id):
            subtitle = _("Turned off")
        else:
            subtitle = _("Signed in") if account.signed_in else _("Not signed in")
        row = Adw.ActionRow(title=esc(account.display_name), subtitle=subtitle)
        # One line each: a long work address used to wrap mid-word across
        # three lines; ellipsize instead (the full name is in the tooltip).
        row.set_title_lines(1)
        row.set_subtitle_lines(1)
        row.set_tooltip_text(account.display_name)
        row.add_prefix(Gtk.Image.new_from_icon_name(icon))

        # Red chat badge (new Teams/Chat messages) + accent unread-mail badge.
        # Both are filled in by the notifier's poll; hidden when their count is 0.
        app = self.get_application()
        notifier = getattr(app, "notifier", None)

        chat_badge = Gtk.Label(valign=Gtk.Align.CENTER)
        chat_badge.add_css_class("cloudy-badge")
        chat_badge.add_css_class("chat")
        chat_badge.add_css_class("numeric")
        row.add_suffix(chat_badge)
        self._account_chat_badges[account.id] = chat_badge
        self._set_badge(chat_badge, notifier.chat_unread_count(account.id) if notifier else 0)

        badge = Gtk.Label(valign=Gtk.Align.CENTER)
        badge.add_css_class("cloudy-badge")
        badge.add_css_class("numeric")
        row.add_suffix(badge)
        self._account_badges[account.id] = badge
        self._set_badge(badge, notifier.unread_count(account.id) if notifier else 0)

        row.set_activatable(True)
        row._account_id = account.id  # carry the id for selection
        return row

    @staticmethod
    def _set_badge(badge: Gtk.Label, count: int) -> None:
        badge.set_text(str(count) if count else "")
        badge.set_visible(bool(count))

    def _set_tab_badge(self, key: str, count: int) -> None:
        """Set the numeric badge on a tab (Adw.ViewStackPage) of the currently
        shown account's view. The ViewSwitcher draws it like Mail/Calendar do."""
        page = getattr(self, "_tab_pages", {}).get(key)
        if page is not None:
            page.set_badge_number(max(0, int(count)))
            page.set_needs_attention(count > 0)

    def set_account_unread(self, account_id: str, count: int) -> None:
        """Update an account row's unread-mail badge (called by the notifier)."""
        badge = self._account_badges.get(account_id)
        if badge is not None:
            self._set_badge(badge, count)
        if account_id == getattr(self, "_account_shown", None):
            self._set_tab_badge("mail", count)

    def set_account_pending_invites(self, account_id: str, count: int) -> None:
        """Update the Calendar tab badge with the number of meeting invitations
        awaiting an answer (called by the notifier's invite sweep). Before the
        Activity feed has loaded, the header bell counts these too."""
        if account_id == getattr(self, "_account_shown", None):
            self._set_tab_badge("calendar", count)
            self._update_bell(account_id)

    def set_account_channel_unread(self, account_id: str, count: int) -> None:
        """Update the Teams tab badge with the number of new posts in starred
        channels (called by the notifier's starred-channel sweep)."""
        if account_id == getattr(self, "_account_shown", None):
            self._set_tab_badge("teams", count)

    def set_account_chat_unread(self, account_id: str, count: int) -> None:
        """Update an account row's red chat badge (called by the notifier)."""
        badge = self._account_chat_badges.get(account_id)
        if badge is not None:
            self._set_badge(badge, count)
        if account_id == getattr(self, "_account_shown", None):
            self._set_tab_badge("chat", count)

    def refresh_account_mail(self, account_id: str) -> None:
        """Reload the open mail list when the notifier sees new mail, so it
        updates live (not only on a manual refresh or tab switch)."""
        if self._account_shown != account_id:
            return
        view = self._account_mail_view
        if view is not None:
            view.refresh_live()

    def refresh_account_chat(self, account_id: str) -> None:
        """Reload the open chat list when the notifier sees new chat activity, so
        the conversation with the new message bumps to the top live (mirrors
        refresh_account_mail)."""
        if self._account_shown != account_id:
            return
        view = self._account_chat_view
        if view is not None and hasattr(view, "refresh_live"):
            view.refresh_live()

    def refresh_account_activity(self, account_id: str) -> None:
        """Reload the open Activity feed when the notifier sees new mail/chat, so
        the feed updates on its own instead of only on a manual refresh."""
        if self._account_shown != account_id:
            return
        view = self._account_activity_view
        if view is not None and hasattr(view, "refresh_live"):
            view.refresh_live()

    def refresh_account_calendar(self, account_id: str) -> None:
        """Reload the open calendar when the notifier sees a new upcoming event,
        so newly added/changed events appear without a manual refresh."""
        if self._account_shown != account_id:
            return
        view = self._account_calendar_view
        if view is not None and hasattr(view, "refresh_live"):
            view.refresh_live()

    # -- per-account mail folder memory (survives account switches) -------
    def remember_mail_folder(self, account_id: str, folder_id: str) -> None:
        self._mail_folder_by_account[account_id] = folder_id

    def last_mail_folder(self, account_id: str):
        return self._mail_folder_by_account.get(account_id)

    def _on_row_selected(self, _list, row) -> None:
        if row is None:
            return
        if getattr(row, "_overview", False):
            self._show_dashboard()
        else:
            account = self._registry.get(getattr(row, "_account_id", ""))
            if account is None:
                return
            self._show_account(account)
        # Narrow window: the split view shows one pane — go to the content.
        self.split_view.set_show_content(True)

    def _show_dashboard(self) -> None:
        from .widgets.dashboard_view import DashboardView

        self._clear_account_views()
        self._account_shown = None

        header = Adw.HeaderBar()
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Refresh"))
        refresh.connect("clicked", lambda *_: self._refresh_overview())
        header.pack_end(refresh)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        view = DashboardView(self)
        toolbar.set_content(_responsive(view, getattr(view, "_split", None)))
        page = Adw.NavigationPage(title=_("Overview"), tag="overview")
        page.set_child(toolbar)
        self.content_nav.replace([page])

    def _refresh_overview(self) -> None:
        # Drop the cached aggregate so the rebuilt dashboard fetches fresh.
        self.get_application().cache.invalidate(prefix="dashboard:")
        self._show_dashboard()

    # -- per-account content ---------------------------------------------
    def _show_account(self, account) -> None:
        module = self._engine.get(account.module_id)
        if module is not None and not self._engine.is_enabled(account.module_id):
            self._show_disabled_account(account)
            return
        caps = capabilities_of(module) if module else []
        # At most five tabs (Files, Mail, Calendar, Chat, Board). A personal
        # (consumer) account has no Teams Chat / channels API, so those are
        # dropped; Mail/Calendar's own Teams/Shared sources are likewise hidden
        # inside those views. Activity and Contacts live in the header.
        tabs = account_tabs(caps, is_personal=account.is_personal)

        stack = Adw.ViewStack()
        self._clear_account_views()
        self._account_stack = stack
        self._account_shown = account.id
        # Each tab starts as an empty holder; its view is built the first time
        # the tab is actually shown (see _build_tab).
        for key in tabs:
            label, icon = CAPABILITY_UI.get(key, (key, "application-x-addon-symbolic"))
            # A BreakpointBin per tab: once the view is built, its list/detail
            # split collapses when the tab gets narrow (see _build_tab).
            host = Adw.BreakpointBin(width_request=MIN_PANE[0],
                                     height_request=MIN_PANE[1])
            self._tab_hosts[key] = host
            page = stack.add_titled(host, key, label)
            page.set_icon_name(icon)
            page.set_use_underline(False)
            self._tab_pages[key] = page

        # Seed the tab badges with the notifier's counts: unread mail, chats
        # with new messages, and meeting invitations awaiting an answer.
        app = self.get_application()
        notifier = getattr(app, "notifier", None)
        if notifier is not None:
            self._set_tab_badge("mail", notifier.unread_count(account.id))
            self._set_tab_badge("chat", notifier.chat_unread_count(account.id))
            self._set_tab_badge("calendar",
                                notifier.pending_invites_count(account.id))
            if hasattr(notifier, "channel_unread_count"):
                self._set_tab_badge("teams",
                                    notifier.channel_unread_count(account.id))

        # Open on the tab the user last left for this account, else Mail.
        first = initial_tab(tabs, self._last_tab.get(account.id))
        if first is not None:
            stack.set_visible_child_name(first)
        stack.connect("notify::visible-child-name", self._on_tab_changed)
        self._build_tab(account, stack.get_visible_child_name())

        header = Adw.HeaderBar()
        switcher = Adw.ViewSwitcher(policy=Adw.ViewSwitcherPolicy.WIDE)
        switcher.set_stack(stack)
        header.set_title_widget(switcher)
        # Narrow: the tabs don't fit in a header — show the account's name up
        # there and move the switcher to a bottom bar (the GNOME pattern).
        narrow_title = Adw.WindowTitle(title=account.display_name)
        switcher_bar = Adw.ViewSwitcherBar(stack=stack)
        # Account sign-in/out/remove live in Preferences → Accounts; each tab
        # carries its own contextual settings. The header switches tabs,
        # refreshes, and opens the account's Contacts and Activity.
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Refresh"))
        refresh.connect("clicked", lambda *_: self._refresh_account(account))
        header.pack_start(refresh)
        bell = BellButton() if tabs and account.signed_in else None
        if bell is not None:
            header.pack_end(bell)
        if "contacts" in caps and account.signed_in:
            people = Gtk.Button(icon_name="system-users-symbolic",
                                tooltip_text=_("Contacts"))
            people.update_property([Gtk.AccessibleProperty.LABEL], [_("Contacts")])
            people.connect("clicked", lambda *_: self.open_contacts(account))
            header.pack_end(people)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(stack)
        toolbar.add_bottom_bar(switcher_bar)

        frame = Adw.BreakpointBin(width_request=MIN_PANE[0], height_request=MIN_PANE[1])
        if bell is not None:
            split = self._build_activity_split(account, toolbar, bell)
            frame.set_child(split)
            # Medium: the panel overlays the tabs instead of squeezing them.
            medium = Adw.Breakpoint.new(
                Adw.BreakpointCondition.parse(ACTIVITY_OVERLAY_BREAKPOINT))
            medium.add_setter(split, "collapsed", True)
            frame.add_breakpoint(medium)
        else:
            split = None
            frame.set_child(toolbar)
        # Breakpoints: only the LAST matching one applies, so each narrower
        # one repeats the setters of the wider ones.
        compact = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(COMPACT_TABS_BREAKPOINT))
        compact.add_setter(switcher, "policy", Adw.ViewSwitcherPolicy.NARROW)
        if split is not None:
            compact.add_setter(split, "collapsed", True)
        frame.add_breakpoint(compact)
        # Narrow: bottom tab bar, and the Activity panel covers the whole page
        # like a pushed page would.
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(SWITCHER_BREAKPOINT))
        narrow.add_setter(header, "title-widget", narrow_title)
        narrow.add_setter(switcher_bar, "reveal", True)
        if split is not None:
            narrow.add_setter(split, "collapsed", True)
            narrow.add_setter(split, "sidebar-width-fraction", 1.0)
            narrow.add_setter(split, "max-sidebar-width", 10000.0)
            narrow.add_setter(split, "min-sidebar-width", 0.0)
        frame.add_breakpoint(narrow)

        page = Adw.NavigationPage(title=account.display_name, tag=f"account:{account.id}")
        page.set_child(frame)
        self.content_nav.replace([page])

    def _build_activity_split(self, account, content, bell) -> Adw.OverlaySplitView:
        """Wrap the account page in an OverlaySplitView whose (right-hand)
        sidebar is the Activity panel, toggled by the header bell."""
        from .widgets.activity_view import ActivityView

        panel_header = Adw.HeaderBar(show_back_button=False)
        panel_header.set_title_widget(Adw.WindowTitle(title=_("Activity")))
        close = Gtk.Button(icon_name="go-previous-symbolic",
                           tooltip_text=_("Close Activity"))
        close.connect("clicked", lambda *_: self.show_activity(False))
        panel_header.pack_start(close)
        view = ActivityView(self, account, columns=1,
                            on_items=lambda items, aid=account.id:
                            self._on_activity_items(aid, items))
        self._account_activity_view = view
        panel = Adw.ToolbarView()
        panel.add_top_bar(panel_header)
        panel.set_content(view)
        panel.add_css_class("cloudy-activity-panel")

        # pin_sidebar: the panel is opened by the bell only — without it the
        # split hides/shows the sidebar on its own whenever a breakpoint
        # (un)collapses it, e.g. on every resize across 920sp.
        split = Adw.OverlaySplitView(sidebar_position=Gtk.PackType.END,
                                     show_sidebar=False, pin_sidebar=True,
                                     enable_show_gesture=False,
                                     min_sidebar_width=320, max_sidebar_width=400,
                                     sidebar_width_fraction=0.32)
        split.set_content(content)
        split.set_sidebar(panel)
        # Docked beside the tabs the bell toggles the panel; overlaid (medium
        # and narrow windows) it covers the bell, so it gets its own close.
        split.bind_property("collapsed", close, "visible",
                            GObject.BindingFlags.SYNC_CREATE)
        bell.button.bind_property("active", split, "show-sidebar",
                                  GObject.BindingFlags.BIDIRECTIONAL
                                  | GObject.BindingFlags.SYNC_CREATE)
        split.connect("notify::show-sidebar", lambda sp, _p, aid=account.id:
                      self._on_activity_shown(aid, sp.get_show_sidebar()))
        self._activity_split = split
        self._bell = bell
        self._update_bell(account.id)
        return split

    def _on_tab_changed(self, stack, _pspec) -> None:
        name = stack.get_visible_child_name()
        if not (self._account_shown and name):
            return
        self._last_tab[self._account_shown] = name
        self._build_tab(self._registry.get(self._account_shown), name)

    #: Views the rest of the window talks to directly (notifier refreshes, deep
    #: links). Filled in by _build_tab as each tab is first shown.
    _VIEW_ATTRS = {
        "mail": "_account_mail_view",
        "chat": "_account_chat_view",
        "calendar": "_account_calendar_view",
    }

    def _clear_account_views(self) -> None:
        """Forget the previous account's tabs. Without this, notifier pushes
        badge detached ViewStackPages and refetch for views no longer in the
        widget tree."""
        self._account_stack = None
        self._activity_split = None  # the header bell's panel (OverlaySplitView)
        self._bell = None
        self._account_activity_view = None
        self._tab_pages = {}   # capability key -> Adw.ViewStackPage (tab badges)
        self._tab_hosts = {}   # capability key -> Adw.Bin holding the view
        self._built_tabs = set()
        for attr in self._VIEW_ATTRS.values():
            setattr(self, attr, None)

    def _build_tab(self, account, key) -> None:
        """Build a tab's view the first time that tab is shown.

        Building all of them up front meant a single account switch created five
        views and fired half a dozen concurrent network loads for tabs nobody
        was looking at — including a Files tab that re-enumerated libraries and
        re-probed the mount table on every switch."""
        host = self._tab_hosts.get(key)
        if account is None or host is None or key in self._built_tabs:
            return
        self._built_tabs.add(key)
        label = CAPABILITY_UI.get(key, (key, ""))[0]
        view = self._capability_placeholder(account, key, label)
        if key in NON_RESPONSIVE_TABS and not isinstance(view, Adw.StatusPage):
            host.set_child(Gtk.ScrolledWindow(
                hscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
                vscrollbar_policy=Gtk.PolicyType.NEVER, child=view))
        else:
            host.set_child(view)
            _add_split_breakpoint(host, getattr(view, "_split", None))
        # A StatusPage stand-in (signed out / nothing to show) is not a view the
        # notifier or deep links can drive — leave the reference at None.
        attr = self._VIEW_ATTRS.get(key)
        if attr and not isinstance(view, Adw.StatusPage):
            setattr(self, attr, view)

    def _show_disabled_account(self, account) -> None:
        from .widgets.format import esc

        self._clear_account_views()
        self._account_shown = account.id
        status = Adw.StatusPage(
            icon_name="action-unavailable-symbolic",
            title=_("%s is turned off") % esc(account.display_name),
            description=_("Turn its services back on in Preferences → Accounts."),
        )
        open_prefs = Gtk.Button(label=_("Open Preferences"), halign=Gtk.Align.CENTER,
                                action_name="app.preferences")
        open_prefs.add_css_class("pill")
        status.set_child(open_prefs)
        header = Adw.HeaderBar()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(status)
        page = Adw.NavigationPage(title=account.display_name, tag=f"account:{account.id}")
        page.set_child(toolbar)
        self.content_nav.replace([page])

    def _refresh_account(self, account) -> None:
        self.get_application().cache.invalidate(prefix=f"{account.id}:")
        self._show_account(account)

    # -- account actions exposed to Preferences ---------------------------
    def sign_in_account(self, account) -> None:
        self._on_sign_in(account)

    def sign_out_account(self, account) -> None:
        self._sign_out(account)

    def remove_account(self, account) -> None:
        self._remove_account(account)

    # -- deep links (e.g. from the dashboard) -----------------------------
    def open_mail(self, account, message_id) -> None:
        """Show the account's Mail tab and open a specific message there."""
        self._select_sidebar_account(account.id)  # builds the account view
        if self._account_shown != account.id:
            return
        if self._account_stack is not None:
            self._account_stack.set_visible_child_name("mail")
        if self._account_mail_view is not None:
            self._account_mail_view.open_message(message_id)

    # open_account_tab (tabs + the "activity" / "contacts" header surfaces)
    # lives in AccountSurfacesMixin (widgets/account_header.py).

    def open_chat(self, account, chat_id) -> None:
        """Show the account's Chat tab and open a specific conversation."""
        self._select_sidebar_account(account.id)
        if self._account_shown != account.id:
            return
        if self._account_stack is not None:
            self._account_stack.set_visible_child_name("chat")
        if self._account_chat_view is not None:
            self._account_chat_view.open_chat(chat_id)

    def open_calendar_event(self, account, event_id) -> None:
        """Show the account's Calendar tab and open a specific event."""
        self._select_sidebar_account(account.id)
        if self._account_shown != account.id:
            return
        if self._account_stack is not None:
            self._account_stack.set_visible_child_name("calendar")
        if self._account_calendar_view is not None:
            self._account_calendar_view.open_event(event_id)

    def _select_sidebar_account(self, account_id) -> None:
        row = self.sidebar_list.get_first_child()
        while row is not None:
            if getattr(row, "_account_id", None) == account_id:
                if self.sidebar_list.get_selected_row() is row:
                    self._show_account(self._registry.get(account_id))
                else:
                    self.sidebar_list.select_row(row)  # emits row-selected
                return
            row = row.get_next_sibling()

    def _sign_out(self, account) -> None:
        app = self.get_application()

        def clear_tokens():
            # Off-thread: GraphAuth's constructor runs msal tenant discovery
            # over the NETWORK (up to ~30s offline) — never block the GTK
            # main loop on it. Token clearing stays best-effort.
            try:
                if account.provider == "microsoft":
                    from .core.auth.msal_graph import GraphAuth

                    GraphAuth(app.microsoft_client_id(), app.secrets,
                              account.id).sign_out()
                elif account.provider == "google":
                    from .core.auth.google_oauth import GoogleAuth

                    GoogleAuth(
                        app.google_client_id(), app.secrets, account.id,
                        client_secret=app.google_client_secret(),
                    ).sign_out()
            except Exception:  # noqa: BLE001 - clearing local token is best-effort
                # Belt and braces: clear the cached blob directly so the UI's
                # "signed out" is never a lie even if the SDK path failed.
                try:
                    kind = ("msal-cache" if account.provider == "microsoft"
                            else "google-token")
                    app.secrets.clear(account.id, kind)
                except Exception:  # noqa: BLE001
                    pass

        from .widgets.source_nav import run_async

        run_async(clear_tokens, lambda _r, _e: False)
        app.evict_account_client(account.id)
        account.signed_in = False
        self._registry.update(account)
        try:
            from .core.eds_publish import remove_account_events_async

            remove_account_events_async(app, account.id)
        except Exception:  # noqa: BLE001 - EDS cleanup is best-effort
            pass
        self.add_toast(_("Signed out. Sign in again to refresh permissions."))
        self._show_account(account)

    def _remove_account(self, account) -> None:
        app = self.get_application()
        secrets = app.secrets
        # Every secret kind any provider stores — "rclone-gdrive" included, or
        # removing a Google account left its live Drive OAuth token in the
        # keyring (silently reused if the account was ever re-added).
        for kind in ("msal-cache", "google-token", "rclone-onedrive",
                     "rclone-gdrive"):
            try:
                secrets.clear(account.id, kind)
            except Exception:  # noqa: BLE001
                pass
        app.evict_account_client(account.id)
        # Drop its cached mail/agenda/chats/libraries ("<id>:" — not a bare
        # prefix, which would also hit "microsoft-10" when removing "-1").
        app.cache.invalidate(prefix=f"{account.id}:")
        self._registry.remove(account.id)
        try:
            from .core.eds_publish import remove_account_events_async

            remove_account_events_async(app, account.id)
        except Exception:  # noqa: BLE001 - EDS cleanup is best-effort
            pass
        if self._account_shown == account.id:
            # Stop notifier pushes from badging/refreshing the removed
            # account's now-detached views.
            self._clear_account_views()
            self._account_shown = None
        self.content_nav.pop_to_tag("welcome")
        self.add_toast(_("Removed %s.") % account.display_name)

    def _capability_placeholder(self, account, key, label) -> Gtk.Widget:
        # Signed-in surfaces get their real views.
        if account.signed_in:
            if key == "files":
                from .widgets.files_view import FilesView

                return FilesView(self, account)
            if key == "mail":
                from .widgets.mail_view import MailView

                return MailView(self, account)
            if key == "calendar":
                from .widgets.calendar_view import CalendarView

                return CalendarView(self, account)
            if key == "chat":
                from .widgets.chat_view import ChatView

                return ChatView(self, account)
            if key == "teams":
                from .widgets.teams_view import TeamsView

                return TeamsView(self, account)

        status = Adw.StatusPage(
            icon_name=CAPABILITY_UI.get(key, (None, "application-x-addon-symbolic"))[1],
            title=label,
        )
        if account.signed_in:
            status.set_description(_("Nothing to show yet."))
        else:
            from .widgets.format import esc

            # StatusPage descriptions are Pango markup — an '&' in the address
            # would otherwise mangle/blank the text.
            status.set_description(
                _("Sign in to %s to load your %s.") % (esc(account.display_name),
                                                       esc(label.lower()))
            )
            button = Gtk.Button(label=_("Sign In"), halign=Gtk.Align.CENTER)
            button.add_css_class("pill")
            button.add_css_class("suggested-action")
            button.connect("clicked", lambda *_: self._on_sign_in(account))
            status.set_child(button)
        return status

    def _on_sign_in(self, account) -> None:
        app = self.get_application()
        if account.provider == "microsoft":
            client_id = app.microsoft_client_id()
            label = _("Microsoft")
        elif account.provider == "google":
            client_id = app.google_client_id()
            label = _("Google")
        else:
            self.add_toast(_("Sign-in for this provider arrives later."))
            return

        if not client_id:
            self._show_setup_needed(label)
            return

        self.add_toast(_("Opening your browser to sign in…"))
        worker = (
            self._microsoft_sign_in_worker
            if account.provider == "microsoft"
            else self._google_sign_in_worker
        )
        threading.Thread(
            target=worker, args=(account, client_id, app.secrets), daemon=True
        ).start()

    def _microsoft_sign_in_worker(self, account, client_id, secrets) -> None:
        from .core.auth.msal_graph import (
            GraphAuth,
            SCOPES_BASE,
            SCOPES_CHANNELS,
            SCOPES_CHAT,
            SCOPES_DIRECTORY,
            SCOPES_FILES,
            SCOPES_GROUPS,
            SCOPES_MAIL,
            SCOPES_MAIL_SHARED,
            SCOPES_MAILBOX_SETTINGS,
            SCOPES_NOTES,
            SCOPES_PEOPLE,
            SCOPES_PRESENCE,
            SCOPES_PRESENCE_WRITE,
            SCOPES_TEAMS,
        )

        try:
            auth = GraphAuth(client_id, secrets, account.id)
            # Request all capability scopes up front so a single consent covers
            # Files, Teams, Mail, Calendar, group + shared mailboxes/calendars,
            # Chat (Teams messages), Teams channels + OneNote (the Teams tab),
            # People (To-field autocomplete + directory search), the
            # organisation directory (Contacts → Directory) and mailbox
            # settings (automatic replies, inbox rules / Block sender).
            result = auth.sign_in_interactive(
                SCOPES_BASE + SCOPES_FILES + SCOPES_TEAMS + SCOPES_GROUPS
                + SCOPES_MAIL + SCOPES_MAIL_SHARED + SCOPES_PEOPLE + SCOPES_CHAT
                + SCOPES_PRESENCE + SCOPES_PRESENCE_WRITE + SCOPES_MAILBOX_SETTINGS
                + SCOPES_DIRECTORY + SCOPES_CHANNELS + SCOPES_NOTES
            )
            try:
                ident = GraphAuth.fetch_userprincipalname(result["access_token"])
            except Exception:  # noqa: BLE001 - identity lookup is best-effort
                ident = None
            GLib.idle_add(self._on_sign_in_result, account, ident, None)
        except Exception as exc:  # noqa: BLE001 - surface any auth failure as a toast
            GLib.idle_add(self._on_sign_in_result, account, None, str(exc))

    def _google_sign_in_worker(self, account, client_id, secrets) -> None:
        from .core.auth.google_oauth import GoogleAuth

        try:
            auth = GoogleAuth(
                client_id, secrets, account.id,
                client_secret=self.get_application().google_client_secret(),
            )
            result = auth.sign_in_interactive(open_url=self.open_uri)
            try:
                ident = GoogleAuth.fetch_email(result["access_token"])
            except Exception:  # noqa: BLE001 - identity lookup is best-effort
                ident = None
            GLib.idle_add(self._on_sign_in_result, account, ident, None)
        except Exception as exc:  # noqa: BLE001 - surface any auth failure as a toast
            GLib.idle_add(self._on_sign_in_result, account, None, str(exc))

    def _on_sign_in_result(self, account, upn, error) -> bool:
        if error:
            self.add_toast(_("Sign-in failed: %s") % error)
            return False
        account.signed_in = True
        if upn:
            account.display_name = upn
        self._registry.update(account)
        self.add_toast(_("Signed in as %s") % account.display_name)
        self._show_account(account)
        return False

    def _show_setup_needed(self, provider_label) -> None:
        dialog = Adw.AlertDialog(
            heading=_("%s sign-in isn’t set up yet") % provider_label,
            body=_(
                "Cloudy needs a %s app ID before it can open the sign-in "
                "page. This is a one-time setup by whoever builds the app — set "
                "CLOUDY_MS_CLIENT_ID / CLOUDY_GOOGLE_CLIENT_ID or the "
                "matching setting. See docs/AUTH.md."
            )
            % provider_label,
        )
        dialog.add_response("close", _("Close"))
        dialog.present(self)

    def push_content(self, page) -> None:
        """Push a page into the content navigation stack (e.g. a mail message)."""
        self.content_nav.push(page)

    def open_uri(self, uri: str) -> None:
        """Open a URI via the portal-aware launcher, on the main thread."""
        GLib.idle_add(lambda: (Gtk.show_uri(self, uri, 0), False)[1])

    # -- system handler entry points (mailto: / .ics) ---------------------
    def _default_mail_account(self):
        """First signed-in mail/calendar-capable account (for system handoffs)."""
        for account in self._registry.accounts():
            if account.signed_in and account.provider in ("microsoft", "google"):
                return account
        return None

    def open_compose_from_mailto(self, uri: str) -> None:
        """Open the compose dialog for a ``mailto:`` URI (default-mail-app role)."""
        from urllib.parse import parse_qs, unquote, urlparse

        account = self._default_mail_account()
        if account is None:
            self.add_toast(_("Sign in to an account to send mail."))
            return
        parsed = urlparse(uri)
        to = unquote(parsed.path)
        query = parse_qs(parsed.query)
        subject = query.get("subject", [""])[0]
        body = query.get("body", [""])[0]

        from .widgets.compose_view import ComposeWindow

        def send(recipients, subj, bod, *, cc=None, bcc=None,
                 attachments=None, importance="normal", read_receipt=False):
            from .widgets.clients import build_account_client

            client = build_account_client(self.get_application(), account)
            client.send_mail(to=recipients, subject=subj, body=bod, cc=cc, bcc=bcc,
                             html=True, attachments=attachments, importance=importance,
                             read_receipt=read_receipt)
            from .widgets.source_nav import invalidate_cached
            invalidate_cached(self.get_application(), account.id, "messages")

        ComposeWindow(self, account, from_label=account.display_name, send_fn=send,
                      to=to, subject=subject, body=body).present()

    def open_event_from_ics(self, path: str) -> None:
        """Open the New event dialog pre-filled from an ``.ics`` file."""
        account = self._default_mail_account()
        if account is None:
            self.add_toast(_("Sign in to an account to add the event."))
            return
        from .widgets.event_compose import EventWindow, parse_ics

        try:
            initial = parse_ics(path)
        except OSError as exc:
            self.add_toast(_("Couldn't read the invite: %s") % exc)
            return

        def create(**fields):
            from .widgets.clients import build_account_client
            from .widgets.source_nav import invalidate_cached

            client = build_account_client(self.get_application(), account)
            result = client.create_event(**fields)
            invalidate_cached(self.get_application(), account.id, "events")
            return result

        EventWindow(self, on_calendar=account.display_name, create_fn=create,
                    initial=initial, title=_("Add Event")).present()

    # -- helpers ----------------------------------------------------------
    def add_toast(self, message: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast(title=message, use_markup=False))

    def add_undo_toast(self, message: str, on_undo, *, label=None,
                       timeout: int = 6) -> None:
        """Show a toast with an action button (default "Undo") that calls
        ``on_undo()`` when pressed. Used for reversible file operations so a
        delete/move/rename can be taken back. ``timeout`` seconds before it
        auto-dismisses (0 = until dismissed)."""
        toast = Adw.Toast(title=message, timeout=timeout, use_markup=False)
        toast.set_button_label(label or _("Undo"))
        toast.connect("button-clicked", lambda _t: on_undo())
        self.toast_overlay.add_toast(toast)


def _add_split_breakpoint(host, split) -> None:
    """Collapse ``split`` (a view's list/detail Adw.NavigationSplitView) when
    ``host`` (an Adw.BreakpointBin) gets narrower than SPLIT_BREAKPOINT, so a
    tab works one pane at a time on a small window instead of forcing the
    window wider. Views reveal their content pane with set_show_content()."""
    if split is None or not isinstance(split, Adw.NavigationSplitView):
        return
    _hide_sidebar_back_buttons(split)
    bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(SPLIT_BREAKPOINT))
    bp.add_setter(split, "collapsed", True)
    host.add_breakpoint(bp)


def _hide_sidebar_back_buttons(split) -> None:
    """An inner sidebar header must not grow a back button: on a collapsed
    (narrow) window it would point at the main sidebar, duplicating the one
    the account header already shows — two stacked back arrows."""
    sidebar = split.get_sidebar()
    stack = [sidebar] if sidebar is not None else []
    while stack:
        widget = stack.pop()
        if isinstance(widget, Adw.HeaderBar):
            widget.set_show_back_button(False)
            continue
        child = widget.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()


def _responsive(child, split) -> Gtk.Widget:
    """Wrap ``child`` in a BreakpointBin that collapses its split on narrow."""
    host = Adw.BreakpointBin(width_request=MIN_PANE[0], height_request=MIN_PANE[1])
    host.set_child(child)
    _add_split_breakpoint(host, split)
    return host
