# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""Mailbox settings surfaces, opened from the Mail tab's menu:

* ``AutoReplyWindow`` — automatic replies / out of office (Graph
  ``mailboxSettings.automaticRepliesSetting``, Gmail vacation responder);
* ``MailRulesWindow`` — inbox rules (Outlook) / filters (Gmail): list,
  enable/disable (Outlook only — Gmail filters have no such state), delete,
  and ``RuleEditorWindow`` to create a simple rule;
* ``confirm_block_sender`` — "Block sender" as a rule (Outlook → Junk Email,
  Gmail → Trash).

All are non-modal windows (the editor convention). Each needs a scope added
in the 2026-10 re-consent bundle (``MailboxSettings.ReadWrite`` /
``gmail.settings.basic``); without it they show an inline "Sign In Again"
instead of failing.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from gettext import gettext as _

from gi.repository import Adw, GObject, Gtk

from ..core.mailtools import RULE_ACTIONS
from .editor_window import EditorWindow
from .format import esc
from .source_nav import (
    friendly_error,
    is_scope_error,
    loading_box,
    run_async,
    status_page,
)

SETTINGS_SCOPE_HINT = _(
    "Cloudy needs permission to manage your mailbox settings. Sign in again to "
    "grant access — everything else keeps working.")
_TIME_FMT = "%Y-%m-%d %H:%M"

_AUDIENCES = (("none", _("Only people in my organization")),
              ("contactsOnly", _("My organization and my contacts")),
              ("all", _("Everyone")))


def _client(window, account):
    from .clients import build_account_client

    return build_account_client(window.get_application(), account)


def _scope_page(window, account) -> Gtk.Widget:
    page = status_page("dialog-password-symbolic", _("Permission Needed"),
                       SETTINGS_SCOPE_HINT)
    btn = Gtk.Button(label=_("Sign In Again"), halign=Gtk.Align.CENTER)
    btn.add_css_class("pill")
    btn.add_css_class("suggested-action")
    btn.connect("clicked", lambda *_a: window.sign_in_account(account))
    page.set_child(btn)
    return page


def _iso_to_text(iso: str) -> str:
    from .event_time import iso_to_local_naive

    dt = iso_to_local_naive(iso) if iso else None
    return dt.strftime(_TIME_FMT) if dt else ""


def _text_to_iso(text: str) -> str | None:
    """``YYYY-MM-DD HH:MM`` (local) → UTC ISO; ``None`` when unparsable."""
    from .event_time import local_to_utc_iso, parse_naive

    dt = parse_naive((text or "").strip().replace(" ", "T", 1))
    if dt is None:
        return None
    return local_to_utc_iso(dt, all_day=False)


# -- automatic replies -------------------------------------------------------
class AutoReplyWindow(EditorWindow):
    def __init__(self, window, account):
        super().__init__(window, title=_("Automatic Replies"),
                         primary_label=_("Save"), default_width=560,
                         default_height=680)
        self._window = window
        self._account = account
        self._ms = account.provider == "microsoft"
        self._settings: dict = {}
        self.primary_btn.set_sensitive(False)
        self.set_body(loading_box(_("Loading…")))
        run_async(lambda: _client(window, account).get_auto_reply(), self._on_loaded)

    def _on_loaded(self, settings, error) -> bool:
        if error:
            if is_scope_error(error):
                self.set_body(_scope_page(self._window, self._account))
            else:
                self.set_body(status_page("dialog-error-symbolic",
                                          _("Couldn't Load Automatic Replies"),
                                          friendly_error(error)))
            return False
        self.build_form(settings or {})
        return False

    def build_form(self, s: dict) -> None:
        from .rich_editor import RichTextEditor

        self._settings = dict(s)
        main = Adw.PreferencesGroup()
        self.enabled = Adw.SwitchRow(title=_("Send Automatic Replies"),
                                     active=bool(s.get("enabled")))
        main.add(self.enabled)
        self.scheduled = Adw.SwitchRow(title=_("Only During a Time Period"),
                                       active=bool(s.get("scheduled")))
        main.add(self.scheduled)
        now = datetime.now().replace(minute=0, second=0, microsecond=0)
        self.start = Adw.EntryRow(title=_("Start (YYYY-MM-DD HH:MM)"))
        self.start.set_text(_iso_to_text(s.get("start", ""))
                            or (now + timedelta(hours=1)).strftime(_TIME_FMT))
        self.end = Adw.EntryRow(title=_("End (YYYY-MM-DD HH:MM)"))
        self.end.set_text(_iso_to_text(s.get("end", ""))
                          or (now + timedelta(days=7)).strftime(_TIME_FMT))
        main.add(self.start)
        main.add(self.end)
        for row in (self.start, self.end):
            self.scheduled.bind_property("active", row, "visible",
                                         GObject.BindingFlags.SYNC_CREATE)

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                       margin_top=18, margin_bottom=18, margin_start=12,
                       margin_end=12)
        page.append(main)

        self.subject = None
        self.contacts_only = self.domain_only = None
        if not self._ms:
            extra = Adw.PreferencesGroup()
            self.subject = Adw.EntryRow(title=_("Subject"))
            self.subject.set_text(s.get("subject") or "")
            extra.add(self.subject)
            self.contacts_only = Adw.SwitchRow(
                title=_("Only Send to My Contacts"),
                active=bool(s.get("contacts_only")))
            extra.add(self.contacts_only)
            if not self._account.is_personal:
                self.domain_only = Adw.SwitchRow(
                    title=_("Only Send to People in My Organization"),
                    active=bool(s.get("domain_only")))
                extra.add(self.domain_only)
            page.append(extra)

        label = Gtk.Label(label=_("Reply inside your organization") if self._ms
                          else _("Message"), xalign=0)
        label.add_css_class("heading")
        page.append(label)
        self.message = RichTextEditor()
        self.message.set_size_request(-1, 180)
        self.message.set_html(s.get("message") or "")
        page.append(self.message)

        self.audience = self.external = None
        if self._ms:
            ext = Adw.PreferencesGroup(title=_("Outside Your Organization"))
            self.audience = Adw.ComboRow(
                title=_("Reply To"),
                model=Gtk.StringList.new([lbl for _k, lbl in _AUDIENCES]))
            keys = [k for k, _l in _AUDIENCES]
            aud = s.get("external_audience") or "none"
            self.audience.set_selected(keys.index(aud) if aud in keys else 0)
            ext.add(self.audience)
            page.append(ext)
            self.external = RichTextEditor()
            self.external.set_size_request(-1, 160)
            self.external.set_html(s.get("external_message") or "")
            page.append(self.external)
            self.audience.connect("notify::selected", lambda *_a: self._sync())
        self.enabled.connect("notify::active", lambda *_a: self._sync())
        self._sync()
        clamp = Adw.Clamp(maximum_size=640, child=page)
        self.set_body(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         vexpand=True, child=clamp))
        self.primary_btn.set_sensitive(True)

    def _sync(self) -> None:
        if self.external is not None and self.audience is not None:
            self.external.set_visible(self.audience.get_selected() != 0)

    def collect(self):
        """The settings dict to save, or an error sentence (str)."""
        out = dict(self._settings)
        out["enabled"] = self.enabled.get_active()
        out["scheduled"] = self.scheduled.get_active()
        if out["enabled"] and out["scheduled"]:
            start, end = _text_to_iso(self.start.get_text()), \
                _text_to_iso(self.end.get_text())
            if not start or not end:
                return _("Enter the start and end as YYYY-MM-DD HH:MM.")
            if end <= start:
                return _("The end must be after the start.")
            out["start"], out["end"] = start, end
        out["message"] = self.message.get_html()[0]
        if self.subject is not None:
            out["subject"] = self.subject.get_text().strip()
            out["contacts_only"] = self.contacts_only.get_active()
            out["domain_only"] = bool(self.domain_only and self.domain_only.get_active())
        if self.audience is not None:
            out["external_audience"] = _AUDIENCES[self.audience.get_selected()][0]
            out["external_message"] = self.external.get_html()[0]
        return out

    def on_primary(self) -> None:
        settings = self.collect()
        if isinstance(settings, str):
            self.toast(settings)
            return
        self.primary_btn.set_sensitive(False)
        self.toast(_("Saving…"))
        window, account = self._window, self._account
        run_async(lambda: _client(window, account).set_auto_reply(settings),
                  self._on_saved)

    def _on_saved(self, _res, error) -> bool:
        if error:
            self.primary_btn.set_sensitive(True)
            self.toast(SETTINGS_SCOPE_HINT if is_scope_error(error) else
                       _("Couldn't save: %s") % friendly_error(error))
            return False
        self._window.add_toast(_("Automatic replies updated"))
        self.close()
        return False


# -- rules -------------------------------------------------------------------
def action_choices(provider: str) -> list[tuple[str, str]]:
    """``[(action, label)]`` a provider's simple rules can do."""
    labels = {"move": _("Move to Folder"), "junk": _("Move to Junk"),
              "delete": _("Delete"), "read": _("Mark as Read"),
              "archive": _("Archive (Skip the Inbox)")}
    if provider == "google":
        labels["move"] = _("Apply Label and Skip the Inbox")
        keys = ("move", "archive", "delete", "read")
    else:
        keys = ("move", "junk", "delete", "read")
    return [(k, labels[k]) for k in keys if k in RULE_ACTIONS]


def describe_rule(rule: dict, folder_names: dict | None = None) -> str:
    """One plain sentence: "From a@x · Subject “y” → Move to Junk"."""
    folder_names = folder_names or {}
    parts = []
    if rule.get("from"):
        parts.append(_("From %s") % ", ".join(rule["from"]))
    if rule.get("subject"):
        parts.append(_("Subject contains “%s”") % rule["subject"])
    if rule.get("query"):
        parts.append(_("Matches “%s”") % rule["query"])
    what = {"junk": _("Move to Junk"), "delete": _("Delete"),
            "read": _("Mark as read"), "archive": _("Skip the Inbox"),
            "other": _("Other actions")}.get(rule.get("action"))
    if rule.get("action") == "move":
        what = _("Move to %s") % folder_names.get(rule.get("folder_id"),
                                                  _("a folder"))
    cond = " · ".join(parts) or _("Any message")
    return f"{cond} → {what}"


class MailRulesWindow(Adw.Window):
    """Non-modal list of the mailbox's rules/filters."""

    def __init__(self, window, account):
        super().__init__(modal=False, title=_("Rules") if account.provider
                         == "microsoft" else _("Filters"), default_width=560,
                         default_height=560)
        app = window.get_application()
        if app is not None:
            self.set_application(app)
        self._window = window
        self._account = account
        self._ms = account.provider == "microsoft"
        self._folders: list[dict] = []
        self.rules: list[dict] = []
        new_btn = Gtk.Button(label=_("New Rule") if self._ms else _("New Filter"))
        new_btn.add_css_class("suggested-action")
        new_btn.connect("clicked", lambda *_a: self.new_rule())
        header = Adw.HeaderBar()
        header.pack_start(new_btn)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        self._body = Adw.Bin()
        toolbar.set_content(self._body)
        self._toast = Adw.ToastOverlay(child=toolbar)
        self.set_content(self._toast)
        esc_ctrl = Gtk.ShortcutController()
        esc_ctrl.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string("Escape"),
            action=Gtk.NamedAction.new("window.close")))
        self.add_controller(esc_ctrl)
        self.reload()

    def toast(self, text: str) -> None:
        self._toast.add_toast(Adw.Toast(title=text, use_markup=False))

    def reload(self) -> None:
        self._body.set_child(loading_box(_("Loading…")))
        window, account = self._window, self._account

        def work():
            client = _client(window, account)
            rules = client.list_mail_rules()
            try:
                folders = client.list_folders()
            except Exception:  # noqa: BLE001 - names only
                folders = []
            return rules, folders

        run_async(work, self._on_loaded)

    def _on_loaded(self, result, error) -> bool:
        if error:
            if is_scope_error(error):
                self._body.set_child(_scope_page(self._window, self._account))
            else:
                self._body.set_child(status_page(
                    "dialog-error-symbolic", _("Couldn't Load Rules"),
                    friendly_error(error)))
            return False
        self.rules, self._folders = result
        self.render()
        return False

    def folder_names(self) -> dict:
        return {f.get("id"): f.get("name", "") for f in self._folders}

    def render(self) -> None:
        if not self.rules:
            self._body.set_child(status_page(
                "mail-send-receive-symbolic",
                _("No Rules") if self._ms else _("No Filters"),
                _("Rules sort, file or block incoming mail automatically. "
                  "Use Block Sender on a message, or create one.")))
            return
        group = Adw.PreferencesGroup()
        names = self.folder_names()
        for rule in self.rules:
            summary = describe_rule(rule, names)
            row = Adw.ActionRow(title=esc(rule.get("name") or summary),
                                subtitle=esc(summary) if rule.get("name") else "")
            row.set_subtitle_lines(2)
            if self._ms:
                switch = Gtk.Switch(active=rule.get("enabled", True),
                                    valign=Gtk.Align.CENTER,
                                    tooltip_text=_("Turn this rule on or off"))
                switch.connect("notify::active", self._on_toggled, rule)
                row.add_suffix(switch)
            delete = Gtk.Button(icon_name="user-trash-symbolic",
                                valign=Gtk.Align.CENTER, tooltip_text=_("Delete"))
            delete.add_css_class("flat")
            delete.connect("clicked", lambda _b, r=rule: self.confirm_delete(r))
            row.add_suffix(delete)
            group.add(row)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=18,
                       margin_bottom=18, margin_start=12, margin_end=12)
        page.append(group)
        self._body.set_child(Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True,
            child=Adw.Clamp(maximum_size=640, child=page)))

    def _on_toggled(self, switch, _pspec, rule) -> None:
        enabled = switch.get_active()
        window, account = self._window, self._account

        def done(_r, error) -> bool:
            if error:
                self.toast(_("Couldn't change the rule: %s") % friendly_error(error))
                self.reload()
            return False

        run_async(lambda: _client(window, account).set_mail_rule_enabled(
            rule["id"], enabled), done)

    def confirm_delete(self, rule) -> None:
        dialog = Adw.AlertDialog(heading=_("Delete Rule?") if self._ms
                                 else _("Delete Filter?"),
                                 body=describe_rule(rule, self.folder_names()))
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("delete", _("Delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")
        window, account = self._window, self._account

        def done(_r, error) -> bool:
            if error:
                self.toast(_("Couldn't delete: %s") % friendly_error(error))
            self.reload()
            return False

        dialog.connect("response", lambda _d, r: r == "delete" and run_async(
            lambda: _client(window, account).delete_mail_rule(rule["id"]), done))
        dialog.present(self)

    def new_rule(self, prefill: dict | None = None) -> None:
        RuleEditorWindow(self._window, self._account, folders=self._folders,
                         prefill=prefill, on_saved=lambda _r: self.reload()).present()


class RuleEditorWindow(EditorWindow):
    def __init__(self, window, account, *, folders=None, prefill=None,
                 on_saved=None):
        ms = account.provider == "microsoft"
        super().__init__(window, title=_("New Rule") if ms else _("New Filter"),
                         primary_label=_("Create"), default_width=520,
                         default_height=520)
        self._window = window
        self._account = account
        self._on_saved = on_saved
        prefill = prefill or {}
        # Move targets: real folders/labels (no virtual or system-only ones).
        self._folders = [f for f in folders or []
                         if f.get("id") and f.get("id") not in (
                             "unread", "DRAFT", "SENT", "STARRED", "IMPORTANT",
                             "INBOX", "TRASH", "SPAM")
                         and not str(f.get("id")).startswith(("group:", "shared:"))
                         and f.get("well_known") not in ("inbox", "drafts",
                                                         "sentitems", "outbox")]
        group = Adw.PreferencesGroup(
            description=_("Applies to new mail arriving in your inbox."))
        self.name = None
        if ms:
            self.name = Adw.EntryRow(title=_("Name"))
            self.name.set_text(prefill.get("name", ""))
            group.add(self.name)
        self.sender = Adw.EntryRow(title=_("From (addresses, comma-separated)"))
        self.sender.set_text(", ".join(prefill.get("from") or []))
        group.add(self.sender)
        self.subject = Adw.EntryRow(title=_("Subject Contains"))
        self.subject.set_text(prefill.get("subject", ""))
        group.add(self.subject)
        self._actions = action_choices(account.provider)
        self.action = Adw.ComboRow(title=_("Then"), model=Gtk.StringList.new(
            [lbl for _k, lbl in self._actions]))
        keys = [k for k, _l in self._actions]
        if prefill.get("action") in keys:
            self.action.set_selected(keys.index(prefill["action"]))
        group.add(self.action)
        self.folder = Adw.ComboRow(
            title=_("Folder") if ms else _("Label"),
            model=Gtk.StringList.new([f.get("name", "") for f in self._folders]
                                     or [_("None")]))
        group.add(self.folder)
        self.action.connect("notify::selected", lambda *_a: self._sync())
        self._sync()
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=18,
                       margin_bottom=18, margin_start=12, margin_end=12)
        page.append(group)
        self.set_body(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         child=Adw.Clamp(maximum_size=560,
                                                         child=page)))

    def selected_action(self) -> str:
        idx = self.action.get_selected()
        return self._actions[idx][0] if 0 <= idx < len(self._actions) else ""

    def _sync(self) -> None:
        self.folder.set_visible(self.selected_action() == "move")

    def collect(self) -> dict:
        from ..core.contacts import recipient_addresses

        rule = {"from": recipient_addresses(self.sender.get_text()),
                "subject": self.subject.get_text().strip(),
                "action": self.selected_action(), "enabled": True}
        if self.name is not None:
            rule["name"] = self.name.get_text().strip()
        if rule["action"] == "move" and self._folders:
            idx = self.folder.get_selected()
            if 0 <= idx < len(self._folders):
                rule["folder_id"] = self._folders[idx]["id"]
        return rule

    def on_primary(self) -> None:
        rule = self.collect()
        if not (rule["from"] or rule["subject"]):
            self.toast(_("Add a sender or subject for the rule to match."))
            return
        self.primary_btn.set_sensitive(False)
        window, account = self._window, self._account
        run_async(lambda: _client(window, account).create_mail_rule(rule),
                  self._on_done)

    def _on_done(self, result, error) -> bool:
        if error:
            self.primary_btn.set_sensitive(True)
            self.toast(SETTINGS_SCOPE_HINT if is_scope_error(error)
                       else _("Couldn't create it: %s") % friendly_error(error))
            return False
        self._window.add_toast(_("Rule created"))
        if self._on_saved is not None:
            self._on_saved(result)
        self.close()
        return False


def confirm_block_sender(window, account, address: str, on_blocked=None) -> None:
    """Ask, then add the provider's "Block sender" rule. ``on_blocked()``
    runs after the rule exists (the Mail view then moves the open message)."""
    ms = account.provider == "microsoft"
    dialog = Adw.AlertDialog(
        heading=_("Block %s?") % address,
        body=_("New mail from this sender will go to Junk Email. You can "
               "remove the rule under Rules.") if ms else
        _("New mail from this sender will go to Trash. You can remove the "
          "filter under Filters."))
    dialog.add_response("cancel", _("Cancel"))
    dialog.add_response("block", _("Block"))
    dialog.set_response_appearance("block", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_close_response("cancel")

    def done(_r, error) -> bool:
        if error:
            window.add_toast(SETTINGS_SCOPE_HINT if is_scope_error(error)
                             else _("Couldn't block: %s") % friendly_error(error))
            return False
        window.add_toast(_("Blocked %s") % address)
        if on_blocked is not None:
            on_blocked()
        return False

    def on_response(_d, response):
        if response == "block":
            run_async(lambda: _client(window, account).block_sender(address), done)

    dialog.connect("response", on_response)
    dialog.present(window)


# -- signature ---------------------------------------------------------------
class SignatureWindow(EditorWindow):
    """Rich (HTML) e-mail signature editor for one account. Stored on the
    account (``signature_html`` + its plain-text ``signature``) — no GSettings
    key. Formatting, colours, links and lists are kept; pictures are not (a
    signature has no attachment to carry them, and Gmail strips data: URIs)."""

    def __init__(self, parent, account, *, on_saved=None):
        super().__init__(parent, title=_("Email Signature"),
                         primary_label=_("Save"), default_width=560,
                         default_height=420)
        from .rich_editor import RichTextEditor

        self._account = account
        self._on_saved = on_saved
        self.editor = RichTextEditor()
        rich = getattr(account, "signature_html", "") or ""
        if rich:
            self.editor.set_html(rich)
        else:
            self.editor.set_plain_text(getattr(account, "signature", "") or "")
        hint = Gtk.Label(
            label=_("Added below new messages, replies and forwards."),
            xalign=0, wrap=True)
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=12,
                      margin_end=12)
        box.append(hint)
        box.append(self.editor)
        self.set_body(box)
        self.connect("map", lambda *_a: self.editor.grab_focus())

    def collect(self) -> tuple[str, str, bool]:
        """``(html, plain, dropped_images)``."""
        import re

        html, inline = self.editor.get_html()
        plain = self.editor.get_plain_text().strip()
        if inline:
            html = re.sub(r"<img\b[^>]*>", "", html, flags=re.IGNORECASE)
        if not plain:
            html = ""
        return html, plain, bool(inline)

    def on_primary(self) -> None:
        html, plain, dropped = self.collect()
        self._account.signature_html = html
        self._account.signature = plain
        app = self.get_application()
        registry = getattr(app, "registry", None) if app is not None else None
        if registry is not None:
            registry.update(self._account)
        if self._on_saved is not None:
            self._on_saved()
        if dropped:
            self.toast(_("Pictures can't be part of a signature and were left out."))
        self.close()
