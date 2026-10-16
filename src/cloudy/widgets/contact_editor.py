# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Shahab Nedaei
"""New / edit contact window — a non-modal ``EditorWindow`` (the project's
convention for edit-and-submit surfaces), so the user can copy details from a
mail or chat while filling it in.

``save_fn(fields) -> contact`` runs off-thread (create or update on the
account's client) and ``on_saved(contact)`` is called on the main loop once it
succeeds. Fields follow ``core.contacts.clean_contact_fields``. Phone numbers /
addresses beyond the slots shown here are carried through unchanged.
"""

from __future__ import annotations

from gettext import gettext as _

from gi.repository import Adw, Gtk

from ..core.contacts import PHONE_TYPES, clean_contact_fields
from .editor_window import EditorWindow
from .source_nav import friendly_error, is_scope_error, run_async

_EMAIL_SLOTS = 3
_PHONE_LABELS = {"mobile": _("Mobile"), "work": _("Work Phone"),
                 "home": _("Home Phone")}


class ContactEditorWindow(EditorWindow):
    def __init__(self, window, *, save_fn, on_saved=None,
                 contact: dict | None = None, title: str | None = None):
        editing = bool(contact and contact.get("id"))
        super().__init__(window, title=title or (_("Edit Contact") if editing
                                                 else _("New Contact")),
                         primary_label=_("Save") if editing else _("Create"),
                         default_width=520, default_height=640)
        self._window = window
        self._save_fn = save_fn
        self._on_saved = on_saved
        self._contact = dict(contact or {})
        c = self._contact

        name = Adw.PreferencesGroup(title=_("Name"))
        self.given = self._entry(name, _("First Name"), c.get("given_name"))
        self.surname = self._entry(name, _("Last Name"), c.get("surname"))
        if not (c.get("given_name") or c.get("surname")) and c.get("name"):
            # A contact saved with only a display name: show it as the first
            # name so saving doesn't silently drop it.
            self.given.set_text(c["name"])

        mail = Adw.PreferencesGroup(title=_("Email"))
        emails = list(c.get("emails") or [])
        self.emails = []
        for i in range(_EMAIL_SLOTS):
            row = self._entry(mail, _("Email") if i == 0 else _("Email %d") % (i + 1),
                              emails[i]["address"] if i < len(emails) else "")
            row.set_input_purpose(Gtk.InputPurpose.EMAIL)
            self.emails.append(row)
        self._extra_emails = emails[_EMAIL_SLOTS:]
        self._email_labels = [e.get("label", "") for e in emails[:_EMAIL_SLOTS]]

        phone = Adw.PreferencesGroup(title=_("Phone"))
        phones = list(c.get("phones") or [])
        self.phones = {}
        self._extra_phones = []
        for ptype in PHONE_TYPES:
            first = next((p for p in phones if p.get("type") == ptype), None)
            if first is not None:
                phones.remove(first)
            row = self._entry(phone, _PHONE_LABELS[ptype],
                              first["number"] if first else "")
            row.set_input_purpose(Gtk.InputPurpose.PHONE)
            self.phones[ptype] = row
        self._extra_phones = phones

        work = Adw.PreferencesGroup(title=_("Work"))
        self.company = self._entry(work, _("Company"), c.get("company"))
        self.job_title = self._entry(work, _("Job Title"), c.get("job_title"))
        self.department = self._entry(work, _("Department"), c.get("department"))

        notes_group = Adw.PreferencesGroup(title=_("Notes"))
        self.notes = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8,
                                  bottom_margin=8, left_margin=10, right_margin=10,
                                  height_request=96)
        self.notes.update_property([Gtk.AccessibleProperty.LABEL], [_("Notes")])
        self.notes.get_buffer().set_text(c.get("notes") or "")
        frame = Gtk.Frame(child=self.notes)
        frame.add_css_class("view")
        notes_group.add(frame)

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                       margin_top=18, margin_bottom=18, margin_start=12,
                       margin_end=12)
        for group in (name, mail, phone, work, notes_group):
            page.append(group)
        clamp = Adw.Clamp(maximum_size=560, child=page)
        self.set_body(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         vexpand=True, child=clamp))
        self.connect("map", lambda *_a: self.given.grab_focus())

    @staticmethod
    def _entry(group, title: str, text) -> Adw.EntryRow:
        row = Adw.EntryRow(title=title)
        row.set_text(text or "")
        group.add(row)
        return row

    def collect(self) -> dict:
        """The editor's fields (GTK thread), cleaned and ready for a client."""
        emails = []
        for i, row in enumerate(self.emails):
            label = self._email_labels[i] if i < len(self._email_labels) else ""
            emails.append({"address": row.get_text(), "label": label})
        emails += self._extra_emails
        phones = [{"number": row.get_text(), "type": ptype}
                  for ptype, row in self.phones.items()] + self._extra_phones
        buf = self.notes.get_buffer()
        fields = clean_contact_fields({
            "given_name": self.given.get_text(),
            "surname": self.surname.get_text(),
            "emails": emails, "phones": phones,
            "company": self.company.get_text(),
            "job_title": self.job_title.get_text(),
            "department": self.department.get_text(),
            "notes": buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False),
        })
        if self._contact.get("etag"):
            fields["etag"] = self._contact["etag"]
        return fields

    def on_primary(self) -> None:
        fields = self.collect()
        if not (fields["name"] or fields["emails"] or fields["company"]):
            self.toast(_("Add a name or an email address."))
            return
        self.primary_btn.set_sensitive(False)
        self.toast(_("Saving…"))
        save_fn = self._save_fn
        run_async(lambda: save_fn(fields), self._on_done)

    def _on_done(self, contact, error) -> bool:
        if error:
            self.primary_btn.set_sensitive(True)
            if is_scope_error(error):
                self.toast(_("Cloudy needs permission to change your contacts — "
                             "sign out and in again to grant it."))
            else:
                self.toast(_("Couldn't save the contact: %s") % friendly_error(error))
            return False
        if self._on_saved is not None:
            self._on_saved(contact or {})
        self.close()
        return False
