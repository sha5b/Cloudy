# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Preferences, split cleanly in two:

* **General** — app-wide file setup: where libraries mount, the mount layout
  (one folder vs. per account), file caching, the offline-sync master switch,
  and desktop integration (autostart, background, GNOME calendar).
* **Notifications** — banners, relevance level, Do Not Disturb, quiet hours.
* **Accounts** — one expander per account: services on/off (per provider),
  offline sync, mount location, signature, sign in/out and remove.
"""

import re
from gettext import gettext as _


def N_(message: str) -> str:
    """Mark a string for extraction without translating it yet."""
    return message
from pathlib import Path

from gi.repository import Adw, Gio, GLib, GObject, Gtk

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_SIGNATURE_UNSET = N_("Not set — added to new mail, replies and forwards")


class CloudyPreferences(Adw.PreferencesDialog):
    __gtype_name__ = "CloudyPreferences"

    def __init__(self, engine, settings: Gio.Settings, app=None, **kwargs):
        super().__init__(**kwargs)
        self.set_title(_("Preferences"))
        self._engine = engine
        self._settings = settings
        self._app = app

        self._account_rows = []
        self._sync_rows = []  # (Adw.SwitchRow, account) for master-switch updates
        self._reg_handler = None

        self.add(self._general_page())
        self.add(self._notifications_page())
        self.add(self._accounts_page())

    # -- General ----------------------------------------------------------
    def _general_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("General"), name="general",
                                   icon_name="emblem-system-symbolic")

        files = Adw.PreferencesGroup(
            title=_("Files"),
            description=_("Where your cloud drives appear on this computer. "
                          "One Folder puts every library under the mount "
                          "location; Per Account lets each account pick its "
                          "own. On Demand keeps files you open on disk; "
                          "Streaming uses the least disk space."),
        )
        page.add(files)

        self._location_row = Adw.ActionRow(title=_("Mount location"))
        self._location_row.set_subtitle(self._mount_location_display())
        self._location_row.set_subtitle_lines(2)
        choose = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text=_("Choose Folder…"))
        choose.add_css_class("flat")
        choose.update_property([Gtk.AccessibleProperty.LABEL], [_("Choose Folder…")])
        choose.connect("clicked", self._on_choose_location)
        self._location_row.add_suffix(choose)
        self._location_row.set_activatable_widget(choose)
        files.add(self._location_row)

        # Short option labels and no subtitle: a ComboRow shows the selected
        # option as its suffix, and beside a two-line subtitle it got
        # ellipsized to "On…" on narrow windows. The group description
        # explains the options instead.
        layout = Adw.ComboRow(title=_("Mount layout"))
        self._layout_values = ["one-folder", "individual"]
        layout.set_model(Gtk.StringList.new([_("One Folder"), _("Per Account")]))
        layout.set_selected(self._index_of("mount-layout", self._layout_values))
        layout.connect("notify::selected", self._on_layout_changed)
        files.add(layout)

        cache = Adw.ComboRow(title=_("File caching"))
        self._cache_values = ["full", "minimal"]
        cache.set_model(Gtk.StringList.new([_("On Demand"), _("Streaming")]))
        cache.set_selected(self._index_of("cache-mode", self._cache_values))
        cache.connect("notify::selected", self._on_cache_changed)
        files.add(cache)

        # One switch gates per-account offline sync. (The old "Sync type"
        # combo — the 'default-sync-type' key — had no consumer: it only greyed
        # the per-account toggles, and flipping it back to streaming left a
        # running sync on while its toggle showed off.)
        offline_master = Adw.SwitchRow(
            title=_("Offline sync"),
            subtitle=_("Allow two-way offline copies, turned on per account "
                       "on the Accounts page"))
        self._settings.bind("offline-sync-enabled", offline_master, "active",
                            Gio.SettingsBindFlags.DEFAULT)
        offline_master.connect("notify::active", self._on_offline_sync_toggled)
        files.add(offline_master)

        system = Adw.PreferencesGroup(title=_("Desktop Integration"))
        page.add(system)
        autostart = Adw.SwitchRow(
            title=_("Start at login"),
            subtitle=_("Launch Cloudy automatically when you sign in"),
        )
        autostart.set_active(self._settings.get_boolean("autostart"))
        autostart.connect("notify::active", self._on_autostart_changed)
        system.add(autostart)

        background = Adw.SwitchRow(
            title=_("Run in background"),
            subtitle=_("Closing the window keeps Cloudy running; quit with Ctrl+Q"))
        self._settings.bind("run-in-background", background, "active",
                            Gio.SettingsBindFlags.DEFAULT)
        system.add(background)

        eds = Adw.SwitchRow(
            title=_("Show events in the GNOME calendar"),
            subtitle=_("Mirror your calendars into the top bar calendar"))
        self._settings.bind("eds-publish-enabled", eds, "active",
                            Gio.SettingsBindFlags.DEFAULT)
        eds.connect("notify::active", self._on_eds_toggled)
        system.add(eds)

        return page

    # -- Notifications ----------------------------------------------------
    #: Combo value, option label, tooltip explaining it ("Notify me about").
    _NOTIFY_LEVELS = (
        ("all", N_("Everything"),
         N_("A banner for every new message, invitation and reminder")),
        ("digest", N_("Summary"),
         N_("Direct messages and reminders right away, the rest in a periodic summary")),
        ("priority", N_("Important Only"),
         N_("Only direct messages, important mail and reminders; the rest updates badges")),
    )

    def _notifications_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("Notifications"), name="notifications",
                                   icon_name="preferences-system-notifications-symbolic")

        alerts = Adw.PreferencesGroup(
            title=_("Alerts"),
            description=_("When and how Cloudy interrupts you. Summary shows "
                          "direct messages and reminders right away and the "
                          "rest in a periodic summary; Important Only leaves "
                          "routine mail and group chats to the badges."),
        )
        page.add(alerts)

        notify = Adw.SwitchRow(
            title=_("Desktop notifications"),
            subtitle=_("Alert me about new mail, messages and upcoming events"))
        self._settings.bind("notifications-enabled", notify, "active",
                            Gio.SettingsBindFlags.DEFAULT)
        alerts.add(notify)

        # Relevance level: everything, or only direct/important (group-chat
        # chatter and ordinary mail then update badges silently).
        level = Adw.ComboRow(title=_("Notify me about"))
        self._notify_level_values = [v for v, _l, _d in self._NOTIFY_LEVELS]
        level.set_model(Gtk.StringList.new([_(lbl) for _v, lbl, _d in self._NOTIFY_LEVELS]))
        level.set_selected(self._index_of("notify-level", self._notify_level_values))
        # No subtitle: beside one, the selected option got cut to "Ever…" on
        # narrow windows. The group description explains; the tooltip
        # describes the current choice.
        level.set_tooltip_text(_(self._NOTIFY_LEVELS[level.get_selected()][2]))
        level.connect("notify::selected", self._on_notify_level_changed)
        alerts.add(level)

        dnd = Adw.SwitchRow(
            title=_("Respect Do Not Disturb"),
            subtitle=_("Stay silent while GNOME’s Do Not Disturb is on"))
        self._settings.bind("notify-respect-system-dnd", dnd, "active",
                            Gio.SettingsBindFlags.DEFAULT)
        alerts.add(dnd)

        # Quiet hours in their own group.
        quiet_group = Adw.PreferencesGroup(
            title=_("Quiet Hours"),
            description=_("Silence banners during a daily window — badges still update."),
        )
        page.add(quiet_group)

        quiet = Adw.SwitchRow(title=_("Quiet hours"))
        self._settings.bind("quiet-hours-enabled", quiet, "active",
                            Gio.SettingsBindFlags.DEFAULT)
        quiet_group.add(quiet)
        start = self._time_row(_("Start time (HH:MM)"), "quiet-hours-start")
        end = self._time_row(_("End time (HH:MM)"), "quiet-hours-end")
        for row in (start, end):
            quiet.bind_property("active", row, "sensitive",
                                GObject.BindingFlags.SYNC_CREATE)
            quiet_group.add(row)

        # Nothing below the master switch matters while it is off.
        for widget in (level, dnd, quiet_group):
            notify.bind_property("active", widget, "sensitive",
                                 GObject.BindingFlags.SYNC_CREATE)

        return page

    # -- Accounts ---------------------------------------------------------
    def _accounts_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("Accounts"), name="accounts",
                                   icon_name="system-users-symbolic")
        self._accounts_group = Adw.PreferencesGroup(
            title=_("Accounts"),
            description=_("Sign in, sign out, and choose how each account’s files sync."),
        )
        add_btn = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER,
                             tooltip_text=_("Add Account…"))
        add_btn.add_css_class("flat")
        add_btn.update_property([Gtk.AccessibleProperty.LABEL], [_("Add Account…")])
        add_btn.connect("clicked", lambda *_: self._app.activate_action("add-account", None))
        self._accounts_group.set_header_suffix(add_btn)
        page.add(self._accounts_group)

        self._rebuild_accounts()
        registry = getattr(self._app, "registry", None)
        if registry is not None:
            self._reg_handler = registry.connect(
                "changed", lambda *_: self._rebuild_accounts()
            )
            self.connect("closed", self._on_closed)
        return page

    def _on_closed(self, *_args) -> None:
        registry = getattr(self._app, "registry", None)
        if registry is not None and self._reg_handler is not None:
            registry.disconnect(self._reg_handler)
            self._reg_handler = None

    def _rebuild_accounts(self) -> None:
        # Keep open expanders open across a rebuild (toggling a switch inside
        # one triggers a registry/settings change that rebuilds every row).
        expanded = {getattr(r, "_account_id", None) for r in self._account_rows
                    if isinstance(r, Adw.ExpanderRow) and r.get_expanded()}
        for row in self._account_rows:
            self._accounts_group.remove(row)
        self._account_rows = []
        self._sync_rows = []
        registry = getattr(self._app, "registry", None)
        accounts = registry.accounts() if registry else []
        if not accounts:
            row = Adw.ActionRow(
                title=_("No accounts yet"),
                subtitle=_("Add a Microsoft 365 or Google account to get started"),
            )
            self._accounts_group.add(row)
            self._account_rows.append(row)
            return
        for account in accounts:
            row = self._account_row(account)
            row._account_id = account.id  # type: ignore[attr-defined]
            row.set_expanded(account.id in expanded)
            self._accounts_group.add(row)
            self._account_rows.append(row)

    def _account_row(self, account) -> Adw.ExpanderRow:
        from .widgets.format import esc

        module = self._engine.get(account.module_id)
        provider = module.name if module is not None else account.provider
        enabled = self._engine.is_enabled(account.module_id)
        if not enabled:
            status = _("Turned off")
        elif account.signed_in:
            status = _("Signed in")
        else:
            status = _("Not signed in")
        # Title + status only: the old row packed a switch, a Sign In/Out
        # button and a trash button beside the title, which squeezed long
        # addresses to a few characters on narrow windows. Actions now live
        # inside the expander.
        row = Adw.ExpanderRow(title=esc(account.display_name),
                              subtitle=esc(f"{provider} · {status}"))
        row.set_title_lines(1)
        row.set_subtitle_lines(1)
        row.add_prefix(Gtk.Image.new_from_icon_name(
            module.icon_name if module is not None else "avatar-default-symbolic"))
        if account.signed_in and enabled:
            ok = Gtk.Image.new_from_icon_name("object-select-symbolic")
            ok.add_css_class("success")
            ok.set_tooltip_text(_("Signed in"))
            row.add_suffix(ok)

        # Module on/off is per provider: it turns every account of this
        # provider on or off, and the subtitle says so.
        active = Adw.SwitchRow(
            title=_("Services enabled"),
            subtitle=_("Applies to all %s accounts") % esc(provider))
        active.set_active(enabled)
        active.connect("notify::active", self._on_account_active, account)
        row.add_row(active)

        # Per-account file settings (greyed out until their prerequisite in
        # General is set, so the options are always discoverable).
        row.add_row(self._sync_row(account))
        row.add_row(self._mount_location_row(account))
        row.add_row(self._signature_row(account))

        if account.signed_in:
            auth = Adw.ButtonRow(title=_("Sign Out"))
            auth.connect("activated", lambda *_: self._account_action("sign_out_account", account))
        else:
            auth = Adw.ButtonRow(title=_("Sign In"))
            auth.add_css_class("suggested-action")
            auth.connect("activated", lambda *_: self._account_action("sign_in_account", account))
        row.add_row(auth)
        remove = Adw.ButtonRow(title=_("Remove Account…"))
        remove.add_css_class("destructive-action")
        remove.connect("activated", lambda *_: self._confirm_remove(account))
        row.add_row(remove)
        return row

    def _confirm_remove(self, account) -> None:
        """Removing deletes the account's tokens from the keyring and forgets
        its settings — ask first (it used to happen on a single click)."""
        from .widgets.format import esc

        dialog = Adw.AlertDialog(
            heading=_("Remove Account?"),
            body=_("%s will be removed from Cloudy and its sign-in deleted from "
                   "this computer. Your mail, calendars and files stay in the cloud.")
            % esc(account.display_name),
            body_use_markup=True,
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("remove", _("Remove"))
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect(
            "response",
            lambda _d, resp: resp == "remove"
            and self._account_action("remove_account", account))
        dialog.present(self)

    # -- per-account email signature -------------------------------------
    def _signature_row(self, account) -> Adw.ActionRow:
        from .widgets.format import esc

        sig = (getattr(account, "signature", "") or "").strip()
        row = Adw.ActionRow(
            title=_("Email signature"),
            subtitle=esc(sig.splitlines()[0] if sig else _(_SIGNATURE_UNSET)))
        row.set_subtitle_lines(1)
        edit = Gtk.Button(icon_name="document-edit-symbolic", valign=Gtk.Align.CENTER,
                          tooltip_text=_("Edit Signature…"))
        edit.add_css_class("flat")
        edit.update_property([Gtk.AccessibleProperty.LABEL], [_("Edit Signature…")])
        edit.connect("clicked", lambda *_: self._edit_signature(account, row))
        row.add_suffix(edit)
        row.set_activatable_widget(edit)
        return row

    def _edit_signature(self, account, row) -> None:
        """Open the rich signature editor — a non-modal window (the editor
        convention), so a signature can be copied together from a mail."""
        from .widgets.format import esc
        from .widgets.mail_settings import SignatureWindow

        parent = self._app.props.active_window if self._app else None
        if parent is None:
            return

        def saved():
            sig = (account.signature or "").strip()
            row.set_subtitle(esc(sig.splitlines()[0] if sig else _(_SIGNATURE_UNSET)))

        SignatureWindow(parent, account, on_saved=saved).present()

    def _sync_row(self, account) -> Adw.SwitchRow:
        master = False
        try:
            master = self._settings.get_boolean("offline-sync-enabled")
        except Exception:  # noqa: BLE001
            pass
        if not master:
            sub = _("Turn on Offline sync in General first")
        elif not account.signed_in:
            sub = _("Sign in to sync this account’s files")
        else:
            sub = _("Keep a two-way offline copy of this account’s files")
        sync_row = Adw.SwitchRow(title=_("Sync files offline"), subtitle=sub)
        sync_row.set_sensitive(master and account.signed_in)
        sync_row.set_active(bool(getattr(account, "full_sync", False)) and master)
        sync_row.connect("notify::active", self._on_sync_toggled, account)
        self._sync_rows.append((sync_row, account))
        return sync_row

    def _mount_location_row(self, account) -> Adw.ActionRow:
        individual = self._setting_str("mount-layout") == "individual"
        if individual:
            loc = (_tilde(account.mount_location) if account.mount_location
                   else _("Default (%s)") % self._mount_location_display())
        else:
            loc = _("Set Mount layout to “Per Account” in General to choose")
        row = Adw.ActionRow(title=_("Mount location"), subtitle=loc)
        row.set_subtitle_lines(2)
        row.set_sensitive(individual)
        choose = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text=_("Choose Folder…"))
        choose.add_css_class("flat")
        choose.update_property([Gtk.AccessibleProperty.LABEL], [_("Choose Folder…")])
        choose.connect("clicked", lambda *_: self._on_choose_account_location(account, row))
        row.add_suffix(choose)
        if individual and account.mount_location:
            clear = Gtk.Button(icon_name="edit-clear-symbolic", valign=Gtk.Align.CENTER,
                               tooltip_text=_("Use the default location"))
            clear.add_css_class("flat")
            clear.connect("clicked", lambda *_: self._set_account_location(account, "", row))
            row.add_suffix(clear)
        return row

    def _on_account_active(self, switch, _param, account) -> None:
        if switch.get_active() == self._engine.is_enabled(account.module_id):
            return
        self._engine.set_enabled(account.module_id, switch.get_active())
        # Refresh the main window's sidebar so the on/off state shows there too.
        registry = getattr(self._app, "registry", None)
        if registry is not None:
            registry.emit("changed")

    def _account_action(self, method: str, account) -> None:
        window = self._app.props.active_window if self._app else None
        if window is not None and hasattr(window, method):
            getattr(window, method)(account)

    # -- per-account sync toggle -----------------------------------------
    def _on_sync_toggled(self, row, _param, account) -> None:
        enabled = row.get_active()
        account.full_sync = enabled
        if getattr(self._app, "registry", None) is not None:
            self._app.registry.update(account)
        manager = getattr(self._app, "sync_manager", None)
        if manager is None:
            return
        if enabled:
            manager.enable(account)
        else:
            manager.disable(account)

    # -- per-account mount location --------------------------------------
    def _on_choose_account_location(self, account, row) -> None:
        dialog = Gtk.FileDialog(title=_("Choose Mount Location for %s") % account.display_name)
        dialog.select_folder(
            self.get_root(), None,
            lambda d, r: self._on_account_location_chosen(d, r, account, row),
        )

    def _on_account_location_chosen(self, dialog, result, account, row) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is not None:
            self._set_account_location(account, folder.get_path(), row)

    def _set_account_location(self, account, path: str, row) -> None:
        account.mount_location = path
        if getattr(self._app, "registry", None) is not None:
            self._app.registry.update(account)
        row.set_subtitle(_tilde(path) if path
                         else _("Default (%s)") % self._mount_location_display())

    # -- General settings handlers ---------------------------------------
    def _mount_location_display(self) -> str:
        loc = self._settings.get_string("mount-location")
        if not loc:
            loc = str(Path(GLib.get_user_data_dir()) / "cloudy" / "mounts")
        return _tilde(loc)

    def _on_choose_location(self, _button) -> None:
        dialog = Gtk.FileDialog(title=_("Choose Mount Location"))
        dialog.select_folder(self.get_root(), None, self._on_location_chosen)

    def _on_location_chosen(self, dialog, result) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is not None:
            self._settings.set_string("mount-location", folder.get_path())
            self._location_row.set_subtitle(self._mount_location_display())

    def _on_layout_changed(self, combo, _param) -> None:
        self._settings.set_string("mount-layout", self._layout_values[combo.get_selected()])
        self._rebuild_accounts()  # show/hide the per-account location rows

    def _on_cache_changed(self, combo, _param) -> None:
        self._settings.set_string("cache-mode", self._cache_values[combo.get_selected()])

    def _on_notify_level_changed(self, combo, _param) -> None:
        idx = combo.get_selected()
        self._settings.set_string("notify-level", self._notify_level_values[idx])
        combo.set_tooltip_text(_(self._NOTIFY_LEVELS[idx][2]))

    def _time_row(self, title: str, key: str) -> Adw.EntryRow:
        """An HH:MM time entry that persists ``key`` only on a valid value (so a
        half-typed time never clobbers the setting), reformatted to zero-padded
        HH:MM for the lexical comparison the notifier does."""
        row = Adw.EntryRow(title=title, input_purpose=Gtk.InputPurpose.DIGITS)
        row.set_text(self._settings.get_string(key))
        row.connect("changed", self._on_time_changed, key)
        return row

    def _on_time_changed(self, row, key: str) -> None:
        m = _TIME_RE.match(row.get_text().strip())
        if m:
            self._settings.set_string(key, f"{int(m.group(1)):02d}:{m.group(2)}")
            row.remove_css_class("error")
        else:
            # Not saved until it parses; say so instead of silently ignoring.
            row.add_css_class("error")

    def _on_offline_sync_toggled(self, _switch, _param) -> None:
        self._rebuild_accounts()  # refresh the per-account sync toggles' state

    def _on_eds_toggled(self, switch, _param) -> None:
        """When the user enables the EDS mirror, backfill from cached events.

        Off-thread: the backfill makes sync EDS D-Bus calls (SourceRegistry,
        per-event create/modify) that would freeze the UI for seconds if run
        in this GTK signal handler."""
        if switch.get_active() and self._app is not None:
            try:
                from .core.eds_publish import publish_all_cached_events_async

                publish_all_cached_events_async(self._app)
            except Exception:  # noqa: BLE001 - preferences must not break on EDS
                pass

    def _on_autostart_changed(self, switch, _param) -> None:
        enabled = switch.get_active()
        self._settings.set_boolean("autostart", enabled)
        _write_autostart(enabled)

    # -- settings helpers -------------------------------------------------
    def _setting_str(self, key: str) -> str:
        return self._settings.get_string(key)

    def _index_of(self, key: str, values: list) -> int:
        current = self._settings.get_string(key)
        return values.index(current) if current in values else 0


def _tilde(path: str) -> str:
    """Show a path under the home folder as ``~/…`` (shorter, and what the
    user recognises from the file manager)."""
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~" + path[len(home):]
    return path


def _write_autostart(enabled: bool) -> None:
    """Create/remove a host autostart .desktop entry (rootless)."""
    path = Path(GLib.get_user_config_dir()) / "autostart" / "io.github.sha5b.Cloudy.desktop"
    try:
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
            # If the app's installed desktop entry is available, copy and adapt
            # it so the autostart file stays consistent with packaging.
            # user_data_dir/applications (~/.local/share/applications) — the
            # old ".parent /" variant pointed at a directory that never exists,
            # so the copy branch was dead and Flatpak installs fell through to
            # a bare "Exec=cloudy" that isn't on the host PATH.
            installed = (Path(GLib.get_user_data_dir()) / "applications"
                         / "io.github.sha5b.Cloudy.desktop")
            if installed.exists():
                text = installed.read_text(encoding="utf-8")
                text = text.replace("Exec=cloudy", "Exec=cloudy --gapplication-service")
                text += "X-GNOME-Autostart-enabled=true\n"
                path.write_text(text, encoding="utf-8")
                return
            path.write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Cloudy\n"
                "Comment=Cloudy background service\n"
                "Exec=cloudy --gapplication-service\n"
                "Icon=io.github.sha5b.Cloudy\n"
                "Categories=Network;Office;\n"
                "Terminal=false\n"
                "X-GNOME-Autostart-enabled=true\n",
                encoding="utf-8",
            )
        elif path.exists():
            path.unlink()
    except OSError:
        pass  # best-effort: autostart is not security-critical
